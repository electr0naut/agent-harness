+++
key = "JSN-2"
title = "Chunk an array"
rank = 2
blocked_by = []
labels = []
+++
Add `src/chunk.js` exporting `chunk(items, size)`.

Acceptance criteria
- AC1: `chunk([1, 2, 3, 4], 2)` returns `[[1, 2], [3, 4]]`.
- AC2: The last chunk may be shorter: `chunk([1, 2, 3], 2)` returns `[[1, 2], [3]]`.
- AC3: An empty array returns `[]`.
- AC4: A `size` that is not a positive integer throws `RangeError`.
- AC5: The input array is not modified.
