Todo list in no particular order, when not contextual to active work or ideas

- Chapters should get a "stitch audio" button to produce a stitch file for that chapter alone, assuming all chunks are rendered
- Attribution is appending instead of replacing in the jsonl? So we're making more and more data? That's probably a bad design.
- For some reason, segmenting then going to script will make weird source/text combos where it just drops a bunch, e.g.:
```json
{"paragraph":16,"text":"\"Wedlock suits you,\" he remarked. I had seen little of Holmes lately. My marriage had drifted us away from each other, and he had remained in our lodgings in Baker Street, buried among his old books. \"I think, Watson, that you have put on seven and a half pounds since I saw you.\" I laughed, and took the armchair he offered.","spans":[{"id":"p16s0","kind":"dialogue","text":"Wedlock suits you,","generated":false},{"id":"p16s1","kind":"narration","text":"he remarked. I had seen little of Holmes lately. My marriage had drifted us away from each other, and he had remained in our lodgings in Baker Street, buried among his old books.","generated":false},{"id":"p16s2","kind":"dialogue","text":"I think, Watson, that you have put on seven and a half pounds since I saw you.","generated":false},{"id":"p16s3","kind":"narration","text":"I laughed, and took the armchair he offered.","generated":false}]}
```
  In that example, it re-ordered the narration and pulled dialoge out?
- let's do some perf tuning, I think there's a ton of slow stuff here. Also we write to disk A LOT, maybe a future issue?
- let's change our model for edits to be in the model instead of a side-car set of edits
- I should be able to change any narration to dialogue and vice versa from the script
- Some stories mess up casing and go ALL CAPPS FOR A WHILE ESPECIALLY WHEN SHOUTING. Let's add an easy way to clean up a lot of formatting at once. Let's also add an easy way on the clean page to merge paragraphs when the clean doesn't do it well.
- Sample speach requires chunks -- let's make that clear
