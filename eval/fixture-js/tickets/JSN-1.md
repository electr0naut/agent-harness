+++
key = "JSN-1"
title = "Slugify"
rank = 1
blocked_by = []
labels = []
+++
Add `src/slug.js` exporting `slugify(text)`.

Acceptance criteria
- AC1: `slugify("Hello World")` returns `"hello-world"`.
- AC2: Runs of spaces, punctuation or underscores collapse to one hyphen: `slugify("a  b__c!!d")` returns `"a-b-c-d"`.
- AC3: Leading and trailing separators are removed: `slugify("  --Hi--  ")` returns `"hi"`.
- AC4: Non-string input throws `TypeError`.
