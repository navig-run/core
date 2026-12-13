- **`navig telegram deletions deleted` reported "nothing recorded yet" while deletions were
  being recorded.** The record fetched the newest rows, then filtered the business catcher's
  rows out of that page, so those rows crowded out every other kind and the view could come
  back empty. It now shows every kind newest-first, and `deletions status` counts the whole
  record instead of the first 500 rows.
