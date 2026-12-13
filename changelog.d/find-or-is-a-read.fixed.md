- **An unattended agent can search files by several names again.** The read-only check refused
  `find … -name a -o -name b` as "carries a flag that writes": it read find's logical OR as an
  output-file flag. `find -delete`, `-exec` and `-fprint` are still refused.
