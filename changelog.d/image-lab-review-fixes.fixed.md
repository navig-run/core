- **Image Lab review fixes (`navig generate …`).** `remove` reported its "untouched area unchanged"
  proof from misaligned bytes and only a quarter of the image; phone photos (EXIF-rotated) sent the
  provider a different frame than the mask; `sizes` crops sat off-centre; palette/greyscale images
  crashed `fix-text`; `cover` generated without `--allow-cloud`; `character --count` was ignored;
  `stamp --describe` gave every file the first file's alt text. All fixed, each with a regression
  test, and every pixel proof now checks the saved file.
