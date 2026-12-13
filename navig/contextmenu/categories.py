"""Category menus: the right tools for the file you clicked, not one list for everything.

A shell verb registered under ``SystemFileAssociations\\<ext>\\shell`` appears only for that
extension — that is the whole mechanism, and it needs no COM handler, no dynamic menu and
no shell extension of our own. So "an MP3 gets audio tools" is a registration decision,
and it stays inside the same reversible value-write model as the rest of the manager.

What this deliberately does not do:

* **No tooltips.** The shell's status-bar hint comes from
  ``IContextMenu::GetCommandString(GCS_HELPTEXT)``, which a static verb cannot supply
  through the registry. A static verb can only be present or absent.
* **No greyed-out entries.** ``LegacyDisable`` removes an item rather than dimming it, so
  an unavailable tool is simply not registered — the honest version of "disabled".

Availability is derived from the programs a tool needs (``requires``), checked on PATH, so
a menu never offers a command that cannot run. A category with no runnable tool is not
registered at all.

The registered command uses the shell's own ``%1`` placeholder. A literal ``{TARGET}`` in
the registry is *not* substituted by Explorer; it was a real defect in the first cut of
this module, and it is why :func:`category_edits` fills the token explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from navig.contextmenu.icons import icon_path
from navig.contextmenu.model import Edit, EditAction, RegistryRef
from navig.contextmenu.registry import (
    CLASSES_ROOT,
    RegistryBackend,
    default_backend,
    expand_env,
    path_exists,
)
from navig.contextmenu.store import Store
from navig.contextmenu.transaction import (
    Plan,
    _capture,
    _now,
    _plan_id,
    _stale_warnings,
)

#: Where the helper scripts live. NAVIG-owned, inside its own data directory: nothing is
#: written next to the user's files and nothing outside `~/.navig/contextmenu` is touched.
BIN_DIR = "bin"

_PWSH = r"C:\Program Files\PowerShell\7\pwsh.exe"
_DEVTOOLS = r"%LOCALAPPDATA%\Navig\devtools\devtools.ps1"
_SEVEN_ZIP = r"C:\Program Files\7-Zip\7zFM.exe"
_CODE = r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe"
_GITBASH = r"C:\Users\%USERNAME%\scoop\apps\git\current\git-bash.exe"
_ECMENU = r"C:\Program Files\Easy Context Menu\EcMenu.exe"
_PXCEditor = r"C:\Program Files\PDF-XChange\PDF Editor\PXCEditor.exe"


@dataclass(frozen=True)
class CategoryTool:
    """One command offered for a file category.

    Either a helper-script action (``script`` + ``action``) or a direct ``command`` with a
    ``{TARGET}`` token — some tools (an editor that opens the file) need no wrapper.
    """

    key: str
    label: str
    script: str = ""
    action: str = ""
    command: str = ""
    requires: tuple[str, ...] = ()
    icon: str = ""
    note: str = ""


@dataclass(frozen=True)
class Category:
    """A file category and the tools it adds to the menu."""

    key: str
    label: str
    extensions: tuple[str, ...]
    icon: str
    script: str
    tools: tuple[CategoryTool, ...]
    note: str = ""


#: The helper scripts are shipped as data: they are written to the data dir on install and
#: run from there, so the registered command never points into the repository.
SCRIPTS: dict[str, str] = {
    "audio.ps1": r'''<#
    NAVIG audio tools - invoked from the Explorer context menu.

    One entry point per action so the registered command stays a single line. Every action
    writes next to the source file and never overwrites an existing file unless -Force.
#>
param(
    [Parameter(Mandatory)][string]$Action,
    [Parameter(Mandatory)][string]$Path
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Path)) { throw "no such file: $Path" }

$dir = Split-Path -Parent $Path
$base = [IO.Path]::GetFileNameWithoutExtension($Path)

function New-Output([string]$suffix, [string]$extension) {
    $out = Join-Path $dir ($base + $suffix + $extension)
    if (Test-Path -LiteralPath $out) { throw "already exists: $out" }
    return $out
}

function Invoke-Ffmpeg([string[]]$Arguments) {
    $exe = (Get-Command ffmpeg -ErrorAction Stop).Source
    & $exe -hide_banner -loglevel error -n @Arguments
    if ($LASTEXITCODE -ne 0) { throw "ffmpeg failed with exit code $LASTEXITCODE" }
}

switch ($Action) {
    'to-wav' {
        $out = New-Output '' '.wav'
        Invoke-Ffmpeg @('-i', $Path, '-vn', '-acodec', 'pcm_s16le', $out)
    }
    'to-mp3' {
        $out = New-Output '' '.mp3'
        Invoke-Ffmpeg @('-i', $Path, '-vn', '-b:a', '320k', $out)
    }
    'cover' {
        $out = New-Output '-cover' '.jpg'
        Invoke-Ffmpeg @('-i', $Path, '-an', '-vcodec', 'copy', $out)
    }
    'info' {
        $probe = (Get-Command ffprobe -ErrorAction Stop).Source
        $json = & $probe -v error -print_format json -show_format -show_streams $Path
        if ($LASTEXITCODE -ne 0) { throw "ffprobe failed with exit code $LASTEXITCODE" }
        $json | Set-Clipboard
    }
    default { throw "unknown action: $Action" }
}
''',
    "image.ps1": r'''<#
    NAVIG image tools - invoked from the Explorer context menu.
#>
param(
    [Parameter(Mandatory)][string]$Action,
    [Parameter(Mandatory)][string]$Path
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Path)) { throw "no such file: $Path" }

$dir = Split-Path -Parent $Path
$base = [IO.Path]::GetFileNameWithoutExtension($Path)

function New-Output([string]$suffix, [string]$extension) {
    $out = Join-Path $dir ($base + $suffix + $extension)
    if (Test-Path -LiteralPath $out) { throw "already exists: $out" }
    return $out
}

switch ($Action) {
    'to-webp' {
        $out = New-Output '' '.webp'
        $magick = (Get-Command magick -ErrorAction Stop).Source
        & $magick $Path -quality 82 $out
        if ($LASTEXITCODE -ne 0) { throw "magick failed with exit code $LASTEXITCODE" }
    }
    'resize-half' {
        $out = New-Output '-half' ([IO.Path]::GetExtension($Path))
        $magick = (Get-Command magick -ErrorAction Stop).Source
        & $magick $Path -resize 50% $out
        if ($LASTEXITCODE -ne 0) { throw "magick failed with exit code $LASTEXITCODE" }
    }
    'info' {
        $magick = (Get-Command magick -ErrorAction Stop).Source
        $text = & $magick identify -verbose $Path | Select-Object -First 60
        if ($LASTEXITCODE -ne 0) { throw "magick failed with exit code $LASTEXITCODE" }
        $text | Set-Clipboard
    }
    default { throw "unknown action: $Action" }
}
''',
    "video.ps1": r'''<#
    NAVIG video tools - invoked from the Explorer context menu.

    Every action writes a NEW file (or folder) beside the source and refuses to overwrite
    it. The source video is never modified.
#>
param(
    [Parameter(Mandatory)][string]$Action,
    [Parameter(Mandatory)][string]$Path
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Path)) { throw "no such file: $Path" }

$dir = Split-Path -Parent $Path
$base = [IO.Path]::GetFileNameWithoutExtension($Path)

function New-Output([string]$suffix, [string]$extension) {
    $out = Join-Path $dir ($base + $suffix + $extension)
    if (Test-Path -LiteralPath $out) { throw "already exists: $out" }
    return $out
}

function Invoke-Ffmpeg([string[]]$Arguments) {
    $exe = (Get-Command ffmpeg -ErrorAction Stop).Source
    & $exe -hide_banner -loglevel error -n @Arguments
    if ($LASTEXITCODE -ne 0) { throw "ffmpeg failed with exit code $LASTEXITCODE" }
}

switch ($Action) {
    'to-mp4' {
        $out = New-Output '' '.mp4'
        Invoke-Ffmpeg @('-i', $Path, '-c:v', 'libx264', '-crf', '20', '-preset', 'medium', '-c:a', 'aac', '-b:a', '192k', $out)
    }
    'to-webm' {
        $out = New-Output '' '.webm'
        Invoke-Ffmpeg @('-i', $Path, '-c:v', 'libvpx-vp9', '-crf', '32', '-b:v', '0', '-c:a', 'libopus', '-b:a', '128k', $out)
    }
    'to-gif' {
        $out = New-Output '' '.gif'
        Invoke-Ffmpeg @('-i', $Path, '-vf', 'fps=12,scale=640:-1:flags=lanczos', $out)
    }
    'to-mp3' {
        $out = New-Output '' '.mp3'
        Invoke-Ffmpeg @('-i', $Path, '-vn', '-acodec', 'libmp3lame', '-b:a', '320k', $out)
    }
    'frames' {
        $out = Join-Path $dir ($base + '-frames')
        if (Test-Path -LiteralPath $out) { throw "already exists: $out" }
        New-Item -ItemType Directory -Path $out | Out-Null
        Invoke-Ffmpeg @('-i', $Path, '-vf', 'fps=1', (Join-Path $out 'frame-%04d.png'))
    }
    'info' {
        $probe = (Get-Command ffprobe -ErrorAction Stop).Source
        $json = & $probe -v error -print_format json -show_format -show_streams $Path
        if ($LASTEXITCODE -ne 0) { throw "ffprobe failed with exit code $LASTEXITCODE" }
        $json | Set-Clipboard
    }
    default { throw "unknown action: $Action" }
}
''',
    "file.ps1": r'''<#
    NAVIG file tools - generic actions shared by every category menu.

    `reveal` / `copy-path` work anywhere. `open-folder-*` opens the folder that CONTAINS
    the clicked file, which is the useful thing for a code or document file. The two
    document conversions use Pandoc and write a new file beside the source.
#>
param(
    [Parameter(Mandatory)][string]$Action,
    [Parameter(Mandatory)][string]$Path
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Path)) { throw "no such file: $Path" }

$parent = Split-Path -Parent $Path
$base = [IO.Path]::GetFileNameWithoutExtension($Path)

function New-Output([string]$extension) {
    $out = Join-Path $parent ($base + $extension)
    if (Test-Path -LiteralPath $out) { throw "already exists: $out" }
    return $out
}

switch ($Action) {
    'reveal' {
        Start-Process -FilePath explorer.exe -ArgumentList ('/select,"' + $Path + '"')
    }
    'copy-path' {
        Set-Clipboard -Value $Path
    }
    'open-folder-pwsh' {
        $exe = (Get-Command pwsh -ErrorAction Stop).Source
        Start-Process -FilePath $exe -ArgumentList '-NoExit' -WorkingDirectory $parent
    }
    'open-folder-gitbash' {
        $candidates = @(
            "$env:USERPROFILE\scoop\apps\git\current\git-bash.exe",
            'C:\Program Files\Git\git-bash.exe'
        )
        $gitbash = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
        if (-not $gitbash) { throw 'git-bash.exe not found' }
        Start-Process -FilePath $gitbash -ArgumentList ('--cd="' + $parent + '"') -WorkingDirectory $parent
    }
    'doc-to-docx' {
        $out = New-Output '.docx'
        $pandoc = (Get-Command pandoc -ErrorAction Stop).Source
        & $pandoc $Path -o $out
        if ($LASTEXITCODE -ne 0) { throw "pandoc failed with exit code $LASTEXITCODE" }
    }
    'doc-to-html' {
        $out = New-Output '.html'
        $pandoc = (Get-Command pandoc -ErrorAction Stop).Source
        & $pandoc $Path -s -o $out
        if ($LASTEXITCODE -ne 0) { throw "pandoc failed with exit code $LASTEXITCODE" }
    }
    default { throw "unknown action: $Action" }
}
''',
}

AUDIO_ICON = r"%SystemRoot%\system32\wmploc.dll,0"
IMAGE_ICON = r"%SystemRoot%\system32\imageres.dll,68"
VIDEO_ICON = r"%SystemRoot%\system32\imageres.dll,178"
ARCHIVE_ICON = r"%ProgramFiles%\7-Zip\7zFM.exe,0"
CODE_ICON = r"%SystemRoot%\system32\shell32.dll,70"
DOCS_ICON = r"%SystemRoot%\system32\shell32.dll,1"
GENERIC_ICONS = {
    "reveal": r"%SystemRoot%\system32\imageres.dll,3",
    "copy-path": r"%SystemRoot%\system32\shell32.dll,70",
}


def _generic_actions() -> tuple[CategoryTool, ...]:
    """Reveal / copy-path for every category: two universally useful file actions."""
    return (
        CategoryTool(
            key="90_reveal",
            label="Reveal in Explorer",
            script="file.ps1",
            action="reveal",
            requires=(_PWSH,),
            icon=GENERIC_ICONS["reveal"],
            note="Opens the containing folder with the file selected.",
        ),
        CategoryTool(
            key="91_copy-path",
            label="Copy file path",
            script="file.ps1",
            action="copy-path",
            requires=(_PWSH,),
            icon=GENERIC_ICONS["copy-path"],
            note="The full path, on the clipboard.",
        ),
    )


CATEGORIES: tuple[Category, ...] = (
    Category(
        key="Audio",
        label="Audio",
        extensions=(".mp3", ".wav", ".flac", ".m4a", ".ogg", ".opus", ".wma"),
        icon=AUDIO_ICON,
        script="audio.ps1",
        note="Audio-only commands, shown only for audio files.",
        tools=(
            CategoryTool(
                key="01_wav",
                label="Convert to WAV",
                script="audio.ps1",
                action="to-wav",
                requires=("ffmpeg.exe",),
                icon=AUDIO_ICON,
                note="Lossless PCM next to the source; refuses to overwrite.",
            ),
            CategoryTool(
                key="02_mp3",
                label="Convert to MP3 (320k)",
                script="audio.ps1",
                action="to-mp3",
                requires=("ffmpeg.exe",),
                icon=AUDIO_ICON,
                note="Re-encodes to 320 kbit/s next to the source.",
            ),
            CategoryTool(
                key="03_cover",
                label="Extract cover art",
                script="audio.ps1",
                action="cover",
                requires=("ffmpeg.exe",),
                icon=IMAGE_ICON,
                note="Writes -cover.jpg beside the file; no-op when there is no artwork.",
            ),
            CategoryTool(
                key="04_info",
                label="Copy audio info (clipboard)",
                script="audio.ps1",
                action="info",
                requires=("ffprobe.exe",),
                icon=r"%SystemRoot%\system32\shell32.dll,70",
                note="ffprobe JSON (format + streams) to the clipboard.",
            ),
            *_generic_actions(),
        ),
    ),
    Category(
        key="PDF",
        label="PDF",
        extensions=(".pdf",),
        icon=r"%SystemRoot%\system32\imageres.dll,123",
        script="",
        note="PDF-only commands, shown only for PDFs.",
        tools=(
            CategoryTool(
                key="01_edit",
                label="Edit PDF",
                command=f'"{_PXCEditor}" "{{TARGET}}"',
                requires=(_PXCEditor,),
                icon=r"%SystemRoot%\system32\imageres.dll,123",
                note="Opens the file in PDF-XChange Editor.",
            ),
            *_generic_actions(),
        ),
    ),
    Category(
        key="Image",
        label="Image",
        extensions=(".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"),
        icon=IMAGE_ICON,
        script="image.ps1",
        note="Image-only commands, shown only for images.",
        tools=(
            CategoryTool(
                key="01_webp",
                label="Convert to WebP",
                script="image.ps1",
                action="to-webp",
                requires=("magick.exe",),
                icon=IMAGE_ICON,
                note="ImageMagick, quality 82, next to the source.",
            ),
            CategoryTool(
                key="02_half",
                label="Resize to 50%",
                script="image.ps1",
                action="resize-half",
                requires=("magick.exe",),
                icon=IMAGE_ICON,
                note="Half size, same format, next to the source.",
            ),
            CategoryTool(
                key="03_info",
                label="Copy image info (clipboard)",
                script="image.ps1",
                action="info",
                requires=("magick.exe",),
                icon=r"%SystemRoot%\system32\shell32.dll,70",
                note="ImageMagick identify output to the clipboard.",
            ),
            *_generic_actions(),
        ),
    ),
    Category(
        key="Video",
        label="Video",
        extensions=(".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv", ".m4v", ".flv", ".ts"),
        icon=VIDEO_ICON,
        script="video.ps1",
        note="Video-only commands, shown only for video files.",
        tools=(
            CategoryTool(
                key="01_mp4",
                label="Convert to MP4 (H.264)",
                script="video.ps1",
                action="to-mp4",
                requires=("ffmpeg.exe",),
                icon=VIDEO_ICON,
                note="H.264 + AAC, CRF 20, next to the source.",
            ),
            CategoryTool(
                key="02_webm",
                label="Convert to WebM (VP9)",
                script="video.ps1",
                action="to-webm",
                requires=("ffmpeg.exe",),
                icon=VIDEO_ICON,
                note="VP9 + Opus; a smaller file, slower to encode.",
            ),
            CategoryTool(
                key="03_gif",
                label="Convert to GIF",
                script="video.ps1",
                action="to-gif",
                requires=("ffmpeg.exe",),
                icon=r"%SystemRoot%\system32\imageres.dll,68",
                note="12 fps, 640 px wide; for short clips.",
            ),
            CategoryTool(
                key="04_mp3",
                label="Extract audio (MP3)",
                script="video.ps1",
                action="to-mp3",
                requires=("ffmpeg.exe",),
                icon=AUDIO_ICON,
                note="320 kbit/s MP3 beside the video.",
            ),
            CategoryTool(
                key="05_frames",
                label="Extract frames (1 fps)",
                script="video.ps1",
                action="frames",
                requires=("ffmpeg.exe",),
                icon=r"%SystemRoot%\system32\shell32.dll,325",
                note="Writes <name>-frames/ next to the video; refuses to overwrite.",
            ),
            CategoryTool(
                key="06_info",
                label="Copy video info (clipboard)",
                script="video.ps1",
                action="info",
                requires=("ffprobe.exe",),
                icon=r"%SystemRoot%\system32\shell32.dll,70",
                note="ffprobe JSON (format + streams) to the clipboard.",
            ),
        ),
    ),
    Category(
        key="Archive",
        label="Archive",
        extensions=(".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz", ".tgz"),
        icon=ARCHIVE_ICON,
        script="",
        note="Archive-only commands, using the devtools engine.",
        tools=(
            CategoryTool(
                key="01_extract-here",
                label="Extract Here",
                command=f'"{_PWSH}" -NoProfile -ExecutionPolicy Bypass -File "{_DEVTOOLS}" extract-here --target "{{TARGET}}"',
                requires=("7z.exe",),
                icon=r"%SystemRoot%\system32\shell32.dll,4",
                note="7-Zip, into the current folder.",
            ),
            CategoryTool(
                key="02_extract-folder",
                label="Extract to Folder",
                command=f'"{_PWSH}" -NoProfile -ExecutionPolicy Bypass -File "{_DEVTOOLS}" extract-folder --target "{{TARGET}}"',
                requires=("7z.exe",),
                icon=r"%SystemRoot%\system32\shell32.dll,267",
                note="7-Zip, into a new folder beside the archive.",
            ),
            CategoryTool(
                key="03_zip",
                label="Add to .zip",
                command=f'"{_PWSH}" -NoProfile -ExecutionPolicy Bypass -File "{_DEVTOOLS}" zip --target "{{TARGET}}"',
                requires=("7z.exe",),
                icon=ARCHIVE_ICON,
                note="Adds the archive to a .zip next to it.",
            ),
            CategoryTool(
                key="05_open",
                label="Open in 7-Zip",
                command=f'"{_SEVEN_ZIP}" "{{TARGET}}"',
                requires=(_SEVEN_ZIP,),
                icon=ARCHIVE_ICON,
                note="Opens the 7-Zip file manager on the archive.",
            ),
            *_generic_actions(),
        ),
    ),
    Category(
        key="Code",
        label="Code",
        extensions=(
            ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".json", ".ps1", ".rs", ".go",
            ".java", ".cs", ".sh", ".yml", ".yaml", ".toml", ".c", ".h", ".cpp", ".hpp",
            ".sql", ".css", ".html",
        ),
        icon=CODE_ICON,
        script="file.ps1",
        note="Source files: open, open the containing folder, reveal, copy the path.",
        tools=(
            CategoryTool(
                key="01_vscode",
                label="Open with VS Code",
                command=f'"{_CODE}" "{{TARGET}}"',
                requires=(_CODE,),
                icon=f"{_CODE},0",
                note="The installed VS Code, on this file.",
            ),
            CategoryTool(
                key="02_pwsh",
                label="Open in PowerShell",
                script="file.ps1",
                action="open-folder-pwsh",
                requires=(_PWSH,),
                icon=r"%SystemRoot%\system32\WindowsPowerShell\v1.0\powershell.exe,0",
                note="PowerShell 7, in the folder that contains the file.",
            ),
            CategoryTool(
                key="03_gitbash",
                label="Open in Git Bash",
                script="file.ps1",
                action="open-folder-gitbash",
                requires=(_GITBASH,),
                icon=f"{_GITBASH},0",
                note="Git Bash, in the folder that contains the file.",
            ),
            *_generic_actions(),
        ),
    ),
    Category(
        key="Docs",
        label="Docs",
        extensions=(".md", ".markdown", ".txt", ".rtf", ".docx", ".odt"),
        icon=DOCS_ICON,
        script="file.ps1",
        note="Documents: convert with Pandoc, copy the text, reveal, copy the path.",
        tools=(
            CategoryTool(
                key="01_docx",
                label="Convert to DOCX",
                script="file.ps1",
                action="doc-to-docx",
                requires=("pandoc.exe",),
                icon=DOCS_ICON,
                note="Pandoc, writing a .docx beside the source.",
            ),
            CategoryTool(
                key="02_html",
                label="Convert to HTML",
                script="file.ps1",
                action="doc-to-html",
                requires=("pandoc.exe",),
                icon=r"%SystemRoot%\system32\imageres.dll,20",
                note="Pandoc, a standalone .html beside the source.",
            ),
            CategoryTool(
                key="03_copy-text",
                label="Copy text contents",
                command=f'"{_ECMENU}" /CopyText "{{TARGET}}"',
                requires=(_ECMENU,),
                icon=r"%SystemRoot%\system32\shell32.dll,70",
                note="Easy Context Menu's own command line, unchanged.",
            ),
            *_generic_actions(),
        ),
    ),
)


def category_icon() -> Path:
    """The icon every category root shows: the NAVIG mark, same file as the main submenu."""
    return icon_path()


def bin_dir(store: Store) -> Path:
    return store.root / BIN_DIR


def script_path(store: Store, name: str) -> Path:
    return bin_dir(store) / name


def ensure_scripts(store: Store) -> list[Path]:
    """Write the helper scripts (idempotent). Never overwrites a differing file blindly.

    Returns the scripts that were written. A script whose content differs is *replaced* —
    it is NAVIG's own file in NAVIG's own directory, and a stale copy would run old
    commands from a menu we advertise as current.
    """
    written: list[Path] = []
    target = bin_dir(store)
    target.mkdir(parents=True, exist_ok=True)
    for name, body in SCRIPTS.items():
        path = target / name
        if path.is_file() and path.read_text(encoding="utf-8") == body:
            continue
        path.write_text(body, encoding="utf-8")
        written.append(path)
    return written


def available_tools(category: Category) -> list[CategoryTool]:
    """Tools whose programs are installed — an absent tool is not registered at all."""
    out: list[CategoryTool] = []
    for tool in category.tools:
        if all(path_exists(expand_env(required)) is not False for required in tool.requires):
            out.append(tool)
    return out


def category_key(category: Category) -> str:
    """The submenu key for a category, deliberately not `NavigTools`.

    `SystemFileAssociations\\.png\\shell\\NavigTools` and `*\\shell\\NavigTools` are the same
    *verb name* in two classes, and the more specific class wins — the general submenu
    vanished on every image. A distinct key per category lets both render.
    """
    return f"Navig{category.key}"


def category_roots(category: Category) -> list[tuple[str, str]]:
    """``(extension, registry path)`` for every extension the category covers."""
    key = category_key(category)
    return [
        (ext, f"{CLASSES_ROOT}\\SystemFileAssociations\\{ext}\\shell\\{key}")
        for ext in category.extensions
    ]


def _command_for(tool: CategoryTool, category: Category, store: Store, pwsh: str) -> str:
    """The command line to register: direct, or a call into the category's helper script."""
    if tool.command:
        command = tool.command
    else:
        script = script_path(store, tool.script or category.script)
        command = (
            f'"{pwsh}" -NoProfile -WindowStyle Hidden -File "{script}" '
            f'"{tool.action}" "{{TARGET}}"'
        )
    # The shell substitutes `%1`; it does NOT substitute a literal `{TARGET}`. This one
    # line is what makes the category menus actually run.
    return expand_env(command.replace("{TARGET}", "%1"))


def category_edits(
    store: Store,
    *,
    backend: RegistryBackend | None = None,
    categories: tuple[Category, ...] = CATEGORIES,
) -> list[Edit]:
    """One ``Navig<Category>`` cascade per extension, holding that category's tools."""
    backend = backend or default_backend()
    pwsh = expand_env(_PWSH)
    edits: list[Edit] = []

    def edit(path: str, name: str, data: str, why: str) -> Edit:
        return Edit(
            EditAction.SET_VALUE,
            RegistryRef("HKCU", path, "64"),
            name=name,
            kind="string",
            data=data,
            rationale=why,
        )

    for category in categories:
        tools = available_tools(category)
        if not tools:
            continue
        for _, root in category_roots(category):
            edits += [
                edit(root, "MUIVerb", category.label, f"{category.label} submenu root"),
                edit(root, "SubCommands", "", "declare the submenu"),
                edit(root, "Icon", str(category_icon()), "submenu icon (NAVIG mark)"),
            ]
            for tool in tools:
                item = f"{root}\\shell\\{tool.key}"
                edits += [
                    edit(item, "MUIVerb", tool.label, f"item label: {tool.label}"),
                    edit(item, "Icon", expand_env(tool.icon or category.icon), "item icon"),
                    edit(
                        f"{item}\\command",
                        "",
                        _command_for(tool, category, store, pwsh),
                        f"command: {tool.action or tool.key}",
                    ),
                ]
    return edits


def category_plan(
    store: Store | None = None,
    *,
    backend: RegistryBackend | None = None,
) -> Plan:
    """A plan that installs every category menu (dry run until applied)."""
    store = store or Store()
    backend = backend or default_backend()
    edits = category_edits(store, backend=backend)
    plan = Plan(id=_plan_id(), profile="categories", created_at=_now(), edits=edits)
    plan.before = _capture(backend, edits)
    plan.warnings.extend(_stale_warnings(backend, plan))
    return plan
