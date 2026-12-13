# Probe the real Explorer context menu for one file, folder, or folder background.
#
# The registry is necessary but not sufficient: the shell can shadow, filter or fail to
# expand a verb. This asks Explorer itself — bind to the item's parent folder, get an
# IContextMenu, render it into a popup menu, and walk the menu with GetMenuStringW. For a
# `SubCommands` cascade the children only exist after IContextMenu2::HandleMenuMsg(
# WM_INITMENUPOPUP), so that is sent before walking one of NAVIG's own submenus.
#
# Deliberately one level deep: a two-level cascade deadlocked this probe on this machine,
# and NAVIG does not register one. Vendor cascades (7-Zip, `Open with`) are reported as
# submenus but not expanded — their items are drawn by their own DLLs at display time.
#
# `-Background` probes the empty-area menu (the desktop, or a folder's background) through
# the folder's IShellView, which is where third-party submenus like EcMenu's "Tools" live.
#
# Usage (Windows PowerShell 5.1, STA):
#   powershell.exe -NoProfile -STA -File core\tools\probe-menu.ps1 -Path C:\path\to\file
#   powershell.exe -NoProfile -STA -File core\tools\probe-menu.ps1 -Path C:\path\to\folder -Json
#   powershell.exe -NoProfile -STA -File core\tools\probe-menu.ps1 -Path C:\path\to\folder -Background
param(
    [Parameter(Mandatory = $true)][string]$Path,
    [switch]$Json,
    [switch]$Background
)

$ErrorActionPreference = 'Stop'

$source = @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class MenuProbe
{
    [ComImport, Guid("000214E6-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellFolder
    {
        [PreserveSig] int ParseDisplayName(IntPtr hwnd, IntPtr pbc, [MarshalAs(UnmanagedType.LPWStr)] string pszDisplayName, out uint pchEaten, out IntPtr ppidl, ref uint pdwAttributes);
        [PreserveSig] int EnumObjects(IntPtr hwnd, int grfFlags, out IntPtr ppenumIDList);
        [PreserveSig] int BindToObject(IntPtr pidl, IntPtr pbc, ref Guid riid, out IntPtr ppv);
        [PreserveSig] int BindToStorage(IntPtr pidl, IntPtr pbc, ref Guid riid, out IntPtr ppv);
        [PreserveSig] int CompareIDs(IntPtr lParam, IntPtr pidl1, IntPtr pidl2);
        [PreserveSig] int CreateViewObject(IntPtr hwndOwner, ref Guid riid, out IntPtr ppv);
        [PreserveSig] int GetAttributesOf(uint cidl, [MarshalAs(UnmanagedType.LPArray)] IntPtr[] apidl, ref uint rgfInOut);
        [PreserveSig] int GetUIObjectOf(IntPtr hwndOwner, uint cidl, [MarshalAs(UnmanagedType.LPArray)] IntPtr[] apidl, ref Guid riid, IntPtr rgfReserved, out IntPtr ppv);
        [PreserveSig] int GetDisplayNameOf(IntPtr pidl, uint uFlags, out IntPtr pName);
        [PreserveSig] int SetNameOf(IntPtr hwnd, IntPtr pidl, [MarshalAs(UnmanagedType.LPWStr)] string pszName, uint uFlags, out IntPtr ppidlOut);
    }

    [ComImport, Guid("000214E4-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IContextMenu
    {
        [PreserveSig] int QueryContextMenu(IntPtr hmenu, uint indexMenu, int idCmdFirst, int idCmdLast, uint uFlags);
        [PreserveSig] int InvokeCommand(IntPtr pici);
        [PreserveSig] int GetCommandString(IntPtr idCmd, uint uFlags, IntPtr reserved, StringBuilder pszName, uint cchMax);
    }

    [ComImport, Guid("000214F4-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IContextMenu2
    {
        // Declared flat, not as `IContextMenu2 : IContextMenu`: .NET appends interface
        // methods only when the base is itself ComImport, and a wrong slot here returns a
        // plausible HRESULT instead of failing loudly. The vtable order is the contract.
        [PreserveSig] int QueryContextMenu(IntPtr hmenu, uint indexMenu, int idCmdFirst, int idCmdLast, uint uFlags);
        [PreserveSig] int InvokeCommand(IntPtr pici);
        [PreserveSig] int GetCommandString(IntPtr idCmd, uint uFlags, IntPtr reserved, StringBuilder pszName, uint cchMax);
        [PreserveSig] int HandleMenuMsg(uint uMsg, IntPtr wParam, IntPtr lParam);
    }

    [ComImport, Guid("000214E3-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellView
    {
        // Declared flat and in vtable order; only GetItemObject is called, but the
        // preceding slots must exist so the call lands on the right entry.
        [PreserveSig] int TranslateAccelerator(IntPtr lpmsg);
        [PreserveSig] int EnableModeless(int fEnable);
        [PreserveSig] int UIActivate(int uState);
        [PreserveSig] int Refresh();
        [PreserveSig] int CreateViewWindow(IntPtr psvPrevious, IntPtr pfs, IntPtr psb, IntPtr prcView, out IntPtr phWnd);
        [PreserveSig] int DestroyViewWindow();
        [PreserveSig] int GetCurrentInfo(IntPtr pfs);
        [PreserveSig] int AddPropertySheetPages(int dwReserved, IntPtr pfn, IntPtr lparam);
        [PreserveSig] int SaveViewState();
        [PreserveSig] int SelectItem(IntPtr pidlItem, uint uFlags);
        [PreserveSig] int GetItemObject(uint uItem, ref Guid riid, out IntPtr ppv);
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr CreateWindowExW(int dwExStyle, string lpClassName, string lpWindowName, int dwStyle, int x, int y, int nWidth, int nHeight, IntPtr hWndParent, IntPtr hMenu, IntPtr hInstance, IntPtr lpParam);

    [DllImport("user32.dll")]
    private static extern bool DestroyWindow(IntPtr hWnd);

    [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
    private static extern int SHParseDisplayName([MarshalAs(UnmanagedType.LPWStr)] string pszName, IntPtr pbc, out IntPtr ppidl, uint sfgaoIn, out uint psfgaoOut);

    [DllImport("shell32.dll")]
    private static extern int SHBindToParent(IntPtr pidl, ref Guid riid, out IntPtr ppv, out IntPtr ppidlLast);

    [DllImport("user32.dll")]
    private static extern IntPtr CreatePopupMenu();

    [DllImport("user32.dll")]
    private static extern bool DestroyMenu(IntPtr hMenu);

    [DllImport("user32.dll")]
    private static extern int GetMenuItemCount(IntPtr hMenu);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetMenuStringW(IntPtr hMenu, uint uIDItem, StringBuilder lpString, int cchMax, uint flags);

    [DllImport("user32.dll")]
    private static extern IntPtr GetSubMenu(IntPtr hMenu, int nPos);

    private const uint MF_BYPOSITION = 0x00000400;
    private const uint WM_INITMENUPOPUP = 0x0117;
    private const uint CMF_NORMAL = 0x00000000;
    private const int ID_CMD_FIRST = 1;
    private const int ID_CMD_LAST = 0x7FFF;

    private static readonly Guid IID_IShellFolder = new Guid("000214E6-0000-0000-C000-000000000046");
    private static readonly Guid IID_IShellView = new Guid("000214E3-0000-0000-C000-000000000046");
    private static readonly Guid IID_IContextMenu = new Guid("000214E4-0000-0000-C000-000000000046");
    private static readonly Guid IID_IContextMenu2 = new Guid("000214F4-0000-0000-C000-000000000046");
    private const uint SVGIO_BACKGROUND = 0x00000000;

    // NAVIG's own cascades: these are the only ones expanded.  The shell only fills a
    // SubCommands cascade after WM_INITMENUPOPUP, and sending it to a vendor handler is
    // both unnecessary and the one shape that deadlocked the original probe.
    private static readonly string[] Expand =
    {
        "NAVIG Tools", "NAVIG Actions", "Image", "Audio", "PDF", "Video", "Archive", "Code", "Docs"
    };

    private static bool ShouldExpand(string label)
    {
        foreach (string name in Expand)
        {
            if (label == name) return true;
        }
        return false;
    }

    private static string Label(IntPtr menu, int position)
    {
        StringBuilder buffer = new StringBuilder(512);
        int length = GetMenuStringW(menu, (uint)position, buffer, buffer.Capacity, MF_BYPOSITION);
        return length > 0 ? buffer.ToString() : "(unlabelled)";
    }

    private static void Walk(IntPtr rootMenu, IntPtr menu, IContextMenu2 handler, int depth, List<string> lines, List<string> labels)
    {
        int count = GetMenuItemCount(menu);
        for (int position = 0; position < count; position++)
        {
            string label = Label(menu, position);
            labels.Add(label);
            IntPtr submenu = GetSubMenu(menu, position);
            string indent = new string(' ', depth * 2);
            if (submenu == IntPtr.Zero || depth >= 1)
            {
                lines.Add(indent + label + (submenu == IntPtr.Zero ? "" : " > (vendor submenu, not expanded)"));
                continue;
            }
            lines.Add(indent + label + " >");
            if (!ShouldExpand(label))
            {
                lines.Add(indent + "  (vendor submenu - drawn by its own DLL, not expanded)");
                continue;
            }
            if (handler != null)
            {
                try
                {
                    int before = GetMenuItemCount(submenu);
                    handler.HandleMenuMsg(WM_INITMENUPOPUP, submenu, (IntPtr)position);
                    int after = GetMenuItemCount(submenu);
                    if (after == 0)
                    {
                        // The background-menu object accepts WM_INITMENUPOPUP and returns
                        // S_OK without filling NAVIG's cascades (Explorer does that with a
                        // real menu window). Read `tools --json` for the registry truth.
                        lines.Add(indent + "  (cascade not enumerable headlessly; registry is authoritative here)");
                    }
                    else if (after == before && before <= 1)
                    {
                        lines.Add(indent + "  (cascade not populated by IContextMenu2; items=" + before + ")");
                    }
                }
                catch (Exception error)
                {
                    lines.Add(indent + "  (HandleMenuMsg failed: " + error.Message + ")");
                }
            }
            Walk(rootMenu, submenu, handler, depth + 1, lines, labels);
        }
    }

    private static string Render(string path, IntPtr contextMenuPointer)
    {
        IContextMenu2 handler = null;
        object menuObject = Marshal.GetObjectForIUnknown(contextMenuPointer);
        try
        {
            IContextMenu menu = (IContextMenu)menuObject;
            handler = menuObject as IContextMenu2;
            if (handler == null)
            {
                // Some background-menu objects answer a direct QueryInterface even when the
                // RCW cast does not expose the interface.
                Guid contextMenu2Iid = IID_IContextMenu2;
                IntPtr second;
                int query = Marshal.QueryInterface(contextMenuPointer, ref contextMenu2Iid, out second);
                if (query == 0)
                {
                    handler = (IContextMenu2)Marshal.GetObjectForIUnknown(second);
                    Marshal.Release(second);
                }
            }

            IntPtr popup = CreatePopupMenu();
            try
            {
                int result = menu.QueryContextMenu(popup, 0, ID_CMD_FIRST, ID_CMD_LAST, CMF_NORMAL);
                if (result < 0) throw new COMException("QueryContextMenu failed", result);

                List<string> lines = new List<string>();
                List<string> labels = new List<string>();
                Walk(popup, popup, handler, 0, lines, labels);

                StringBuilder output = new StringBuilder();
                output.AppendLine("PROBE " + path);
                output.AppendLine("HANDLER2 " + (handler != null ? "yes" : "no"));
                output.AppendLine("ROOTS " + labels.Count);
                foreach (string label in labels) output.AppendLine("ROOT " + label);
                foreach (string line in lines) output.AppendLine("ITEM " + line);
                return output.ToString();
            }
            finally
            {
                DestroyMenu(popup);
            }
        }
        finally
        {
            Marshal.Release(contextMenuPointer);
        }
    }

    /// The menu for a selected file or folder.
    public static string Run(string path)
    {
        IntPtr pidl;
        uint attributes;
        int hr = SHParseDisplayName(path, IntPtr.Zero, out pidl, 0, out attributes);
        if (hr != 0) throw new COMException("SHParseDisplayName failed", hr);

        IntPtr parent;
        IntPtr last;
        Guid shellFolderIid = IID_IShellFolder;
        hr = SHBindToParent(pidl, ref shellFolderIid, out parent, out last);
        if (hr != 0) throw new COMException("SHBindToParent failed", hr);

        IntPtr contextMenuPointer;
        Guid iid = IID_IContextMenu;
        object shellFolder = Marshal.GetObjectForIUnknown(parent);
        try
        {
            IShellFolder folder = (IShellFolder)shellFolder;
            hr = folder.GetUIObjectOf(IntPtr.Zero, 1, new IntPtr[] { last }, ref iid, IntPtr.Zero, out contextMenuPointer);
            if (hr != 0) throw new COMException("GetUIObjectOf(IContextMenu) failed", hr);
        }
        finally
        {
            Marshal.Release(parent);
            Marshal.FreeCoTaskMem(pidl);
        }
        return Render(path, contextMenuPointer);
    }

    /// The folder-background menu (the desktop and an empty folder area): bind the folder's
    /// IShellFolder, create its IShellView and ask it for the background IContextMenu.
    /// This is the surface where a third-party "Tools" submenu is easiest to miss.
    public static string RunBackground(string path)
    {
        IntPtr pidl;
        uint attributes;
        int hr = SHParseDisplayName(path, IntPtr.Zero, out pidl, 0, out attributes);
        if (hr != 0) throw new COMException("SHParseDisplayName failed", hr);

        IntPtr parent;
        IntPtr last;
        Guid shellFolderIid = IID_IShellFolder;
        hr = SHBindToParent(pidl, ref shellFolderIid, out parent, out last);
        if (hr != 0) throw new COMException("SHBindToParent failed", hr);

        IntPtr folderPointer;
        Guid folderIid = IID_IShellFolder;
        IntPtr viewPointer;
        IntPtr contextMenuPointer = IntPtr.Zero;
        object parentFolderObject = Marshal.GetObjectForIUnknown(parent);
        try
        {
            IShellFolder parentFolder = (IShellFolder)parentFolderObject;
            hr = parentFolder.BindToObject(last, IntPtr.Zero, ref folderIid, out folderPointer);
            if (hr != 0) throw new COMException("BindToObject(IShellFolder) failed", hr);
        }
        finally
        {
            Marshal.Release(parent);
            Marshal.FreeCoTaskMem(pidl);
        }

        object folderObject = Marshal.GetObjectForIUnknown(folderPointer);
        string method = "";
        try
        {
            IShellFolder folder = (IShellFolder)folderObject;
            // Try the documented route first (IShellView::GetItemObject), then two
            // fallbacks that some shell folders implement instead. The default view
            // returns E_NOTIMPL for SVGIO_BACKGROUND until it owns a browser window, and
            // a headless probe cannot supply one.
            IntPtr hidden = CreateWindowExW(0, "STATIC", "", 0, 0, 0, 0, 0, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
            try
            {
                Guid viewIid = IID_IShellView;
                hr = folder.CreateViewObject(hidden, ref viewIid, out viewPointer);
                if (hr == 0)
                {
                    object viewObject = Marshal.GetObjectForIUnknown(viewPointer);
                    try
                    {
                        IShellView view = (IShellView)viewObject;
                        Guid menuIid = IID_IContextMenu;
                        hr = view.GetItemObject(SVGIO_BACKGROUND, ref menuIid, out contextMenuPointer);
                    }
                    finally
                    {
                        Marshal.Release(viewPointer);
                    }
                    if (hr == 0) method = "IShellView::GetItemObject";
                }
            }
            finally
            {
                if (hidden != IntPtr.Zero) DestroyWindow(hidden);
            }

            if (contextMenuPointer == IntPtr.Zero)
            {
                Guid menuIid = IID_IContextMenu;
                hr = folder.CreateViewObject(IntPtr.Zero, ref menuIid, out contextMenuPointer);
                if (hr == 0) method = "IShellFolder::CreateViewObject(IContextMenu)";
            }

            if (contextMenuPointer == IntPtr.Zero)
            {
                Guid menuIid = IID_IContextMenu;
                hr = folder.GetUIObjectOf(IntPtr.Zero, 0, new IntPtr[0], ref menuIid, IntPtr.Zero, out contextMenuPointer);
                if (hr == 0) method = "IShellFolder::GetUIObjectOf(background)";
            }

            if (contextMenuPointer == IntPtr.Zero)
            {
                throw new COMException("no background IContextMenu (last hr=0x" + hr.ToString("X8") + ")", hr);
            }
        }
        finally
        {
            Marshal.Release(folderPointer);
        }
        return Render(path + "  [background via " + method + "]", contextMenuPointer);
    }
}
'@

if (-not ('MenuProbe' -as [type])) {
    Add-Type -TypeDefinition $source -Language CSharp
}

$resolved = (Resolve-Path -LiteralPath $Path).Path
$text = if ($Background) { [MenuProbe]::RunBackground($resolved) } else { [MenuProbe]::Run($resolved) }

if ($Json) {
    $items = @()
    foreach ($line in ($text -split "`r?`n")) {
        if ($line.StartsWith('ITEM ')) { $items += $line.Substring(5) }
    }
    $payload = [pscustomobject]@{
        path  = $resolved
        items = $items
    }
    $payload | ConvertTo-Json -Depth 4
} else {
    $text
}
