# Yo Delivery 2.2 release validation

Base commit b3195a4e1674672fb46f3a3fe9d8af8bdcf20e4e. I ran the local checks on isolated test data. See GitHub Actions for the deployment result.

| Check | Result |
|---|---|
| SQLite | 491 discovered, 490 passed, one PostgreSQL pooler test skipped |
| PostgreSQL | 491 passed. Additional run after the table viewer change passed 14 cases, including all new tests and database access. |
| Release crawl | 7,730 requests across 11 profiles, zero reported problems. The crawl stops at 700 URLs per profile and also checks language variants. |
| Chromium | 30 release checks passed. No JavaScript errors reported by that script. |
| Performance | Existing limits passed. The database viewer went from 356 queries to 54 in a local admin check. Ticket search reached 195 and one blog page reached 173. |
| Axe | 63 distinct URLs, two menu checks and three keyboard checks in each of light and dark. Zero reported violations in this sample. |
| Mobile | Six routes at 390 by 844 with zero measured horizontal overflow. Compared with 1200 by 1130. |
| Catalog validation | Zero format problems. The Russian collector went from 711 candidates to 319 after I changed how it reads Python messages and expanded the catalog. I included four patterns for quantities and delivery status. The list includes currency names, example reviews, routes, contact details and other data. It is not a count of untranslated buttons. |
| Static analysis | Pyflakes reported no issues. The initial Bandit run found 114 items. I switched reference codes to secrets, added schema identifier checks, and logged optional failures without including private values. I replaced the global dynamic SQL exclusion with documented local exceptions for reviewed queries. Other exceptions cover public demo passwords, OAuth endpoint URLs, XML output and reproducible samples. The application scan returned zero open findings with those exceptions. The dependency audit found no known vulnerabilities in the requirements. |

I ran the database suites with YO_TEST_SNAPSHOT=1 and a temporary PostgreSQL cluster. I added cleanup for idle database connections and changed the tests that left text files open. These changes do not replace independent security testing. The complete matrix was not repeated after each intermediate phase.

## Browser checks and assumptions

- OpenCV identified a 40 by 20 cm rectangle in a synthetic image with an A4 reference. The two objects must be separate, almost flat and seen from above. The suggested size is a new display heuristic, not a carrier rate.
- The photo tool produced a 1000 by 1000 preview. A seller can select another original image if a complicated background fails. The studio reads a browser file and the publish action uploads the selected product photo.
- A generated QR label matched the test shipment in the image fallback. The server still checks job ownership and the delivery PIN. A matching code does not confirm delivery. Physical EAN and UPC readers were not tested.
- The local face model started with Chromium's simulated camera. With no face, the UI reported tracking unavailable. Stop released the stream. This does not establish accuracy on real people or roads.
- The meal filter is based on curated product slugs, not nutritional or allergy advice. The three kits need the matching grocery items.
- The fare comparison uses the latest observation per trip per day. Missing dates do not receive invented prices.
- The receipt of a review, its score, the support case and the points award share a transaction. Travel bookings stay in tickets.py. The customer support queue remains in helpdesk.py.
- New labels have entries in all six non-English catalogs. English vocabulary and English game prompts are deliberate limitations. The staff admin area has existing English-only text.

## Work that remains before production

Provider contracts, IRP and EDO access, regional storage for Russian accounts, independent security and screen reader evaluation, native language review, hardware benchmarks and live monitoring require further work. Running a server in a second region requires routing, migration, backups and legal review. No such data move was performed.

Check older upload and identity workflows separately. The new camera features stay local, but the original server-side identity and photo review code still exists. Do not promise that every image handled by this service remains local.

## Browser libraries

The static copies avoid third-party requests while handling photos. OpenCV.js comes from @techstark/opencv-js 4.10.0-release.1. Use tools/opencv_csp.py with its original dist/opencv.js to recreate the local bindings without JavaScript string evaluation. ZXing Browser 0.1.5 decodes a still image where native scanning is absent. MediaPipe Tasks Vision 0.10.22-rc.20250304 uses the official float16 face landmark model version 1. See static/vendor for the licenses.

- https://www.npmjs.com/package/@techstark/opencv-js
- https://github.com/zxing-js/browser
- https://ai.google.dev/edge/mediapipe/solutions/vision/face_landmarker/web_js
- https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task

## Follow-up checks for concurrent requests

The first request for a new rate window could race another one. The old code read an empty counter twice and then tried to create the same row twice. I synchronized eight local reads to reproduce it. Seven requests failed. The new code increments the counter in a single database statement. Eight simultaneous visits now count as eight. With a limit of three, exactly three visits pass and the first rejection creates one log entry. The network counter records only requests that passed the individual check.

Cleanup now uses the action and counter type, so one-minute search and tools windows cannot reset ten-minute login or upload limits. A server registers its current release at startup and updates its record on the periodic check. The tests extend the existing person, network and server cases.
