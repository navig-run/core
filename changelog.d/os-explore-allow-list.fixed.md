- **Explore mode in NAVIG OS can read again on new installs.** Since the move away from the old
  desktop shell, a fresh install never received the list of read-only actions, so Explore refused
  harmless lookups such as reading a web page. The list is now installed at every first start. The
  command-line client also prints why a request was refused and exits with an error; it used to stop
  silently.
