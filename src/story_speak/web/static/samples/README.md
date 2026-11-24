# Sample audio

`narration.opus` is the Effects page's built-in voice to try effects on, so the page works before any voice is added.

- **Source:** LibriVox, *The Adventures of Sherlock Holmes* (Version 2), section 1, "A Scandal in Bohemia, Part 1"
  (`adventuresholmes_01_doyle_64kb.mp3`, archive.org item `adventures_sherlock_holmes_rg_librivox`), 71.15 s to
  80.55 s.
- **Licence:** public domain. LibriVox recordings are dedicated to the public domain
  (https://creativecommons.org/licenses/publicdomain/), and the text, by Arthur Conan Doyle (1892), is public domain.
- **Made with:** `ffmpeg -ss 71.15 -t 9.4 -i adventuresholmes_01_doyle_64kb.mp3 -ac 1 -ar 24000
  -af "afade=t=in:d=0.05,afade=t=out:st=9.3:d=0.1" -c:a libopus -b:a 32k narration.opus`
