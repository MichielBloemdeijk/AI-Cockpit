# Food images: the right picture on every food in search

Status: **approved** 2026-11-29 (owner: "build it", 2026-11-30); stage 1 built 2026-11-30.
[Vision](../VISION.md): "show, don't just tell", "cost is a balance", "modular
add-ons that Jarvis builds and maintains".

## Goal

Every food the owner finds in the food tracker's search shows a picture that
looks like what they buy, ideally close to the Albert Heijn / Jumbo webshop
photos. The owner mostly eats AH products and combinations of them. A picture
is either a real product photo (packaged products) or a generated
webshop-style photo (generic foods and dishes), with a food-group emoji as the
last fallback. The owner can swap any food's picture for another photo or a new
generated one.

Not in scope: barcode scanning (rarely used; it keeps working as it does) and
camera photos (removed, see below).

## Owner decisions (2026-11-29)

- No camera-taken pictures: the food tracker's "take or pick a photo" options
  and the hand-pasted Wikimedia address go away.
- Sources: open product photos of AH / Jumbo products, generated images if they
  look good, emoji by food group otherwise.
- No paid image services except image generation.
- Search results matter, barcode scanning does not.

## What was ruled out (2026-11-29)

- **Albert Heijn / Jumbo images directly.** Neither has a public API or terms
  that allow reusing their product photos; the community wrappers use AH's
  internal app API, which AH has removed before. A probe of it was blocked.
- **Google Images.** The Custom Search JSON API is closed to new customers and
  ends on 2027-01-01; taking images from Google's result pages breaks Google's
  terms.
- **Paid catalogues** (FatSecret Premier images, Edamam, Spoonacular): excluded
  by the owner; Wikidata/Commons matching was too patchy.
- **Virtuagym barcodes.** In a probe of the owner's 60 most-used foods, many
  imported barcodes point at other products (Bulk whey -> "Barratt Flumps",
  AH olive oil -> a US oil, Hertog Jan -> a protein product). They are not used
  for pictures.

## Where each picture comes from

| Food in search | Picture |
|---|---|
| Open Food Facts product (packaged) | Its front photo, which is a photo of the real pack. AH and Jumbo products rank first. |
| NEVO generic food or dish | A generated webshop-style photo, stored in the app. |
| The owner's own foods (608 from Virtuagym, plus new ones) | A checked Open Food Facts match for branded products, otherwise generated. |
| Anything without a picture yet | An emoji for its food group (NEVO's 27 groups, plus a mapping for own foods). |

Open Food Facts (ODbL / CC BY-SA photos) has about 3,100 products sold at AH
and about 1,500 with an AH brand (count on 2026-11-29); coverage of the AH
range is partial, so generated images carry generic foods.

## Design

### A. Platform: apps can generate images (core)

A new platform call for app functions, `images.generate`:

```
images.generate({prompt, name, size?: "512"|"1024", style?: "product"})
  -> {name, size, content_type}   # a JPEG written to the app's files
```

- Granted in the manifest: `"grants": {"images": true}`. No key reaches the app;
  the platform uses the backend's OpenAI key (`settings.openai_api_key`).
- The model and quality are one platform setting (default
  `gpt-image-2.5-flare`, low, 1024 px: the cheapest that still looks right,
  see "Cost"), so a better or cheaper model is a one-line change.
- The platform keeps the style instruction for `style: "product"` (the pilot
  prompt below), so every app gets the same webshop look.
- Each call is recorded (app, prompt, model, tokens) for cost reporting; a
  per-app daily limit (default 300) stops a runaway loop from spending.
- `MemoryServices` serves a placeholder image, so package checks and tests run
  offline.
- Builders (Jarvis's app instructions and the package check) learn the grant.

### B. Food tracker: pictures in search (app change, built by Jarvis)

1. **Search results** show a picture for every row: the Open Food Facts photo,
   the food's stored image, or the group emoji. Open Food Facts results with
   brand or store AH / Jumbo come first.
2. **NEVO images** live in app files (`images/nevo-<code>.jpg`, 512 px, about
   40 KB each). A function `generate_images` takes a list of foods and fills the
   missing ones in the background; the search shows the emoji until the image
   exists.
3. **Which NEVO foods get images up front**: the owner's choice (see "Open
   decision"). Any food the owner adds to the diary, a meal or a favourite gets
   its image at that moment if it has none.
4. **Swap picture**: on a food's detail, "Other picture" shows Open Food Facts
   candidates for its name (AH / Jumbo first) and a "Generate" button; the
   owner taps one. Generated and chosen images replace the old one.
5. **Removed**: own photos (camera/picker), the Wikimedia address field and the
   camera grant, if nothing else in the app uses it.

### C. One-off fill for the owner's own foods

A Jarvis task (on the subscription) goes through the 608 own foods, most used
first:

- branded foods: search Open Food Facts by name and brand, look at the top
  candidates' photos and names, and keep one only when it is clearly the same
  product (AH product for an AH food, and so on); never from the Virtuagym
  barcode alone;
- dishes, fresh foods and unmatched ones: generate;
- it writes `image_url` + credit/licence for Open Food Facts photos, or the
  generated file, and reports counts and the foods it was unsure about.

## Cost

Image output is $30 / 1M tokens for the `gpt-image-2.x` models (OpenAI model
page). Measured output tokens per 1024 px image (2026-11-29):

| Model, quality | Output tokens | ~Cost per image | Look |
|---|---|---|---|
| `gpt-image-2.6-flare`, medium | 1,449 | $0.043 | best (pilot) |
| `gpt-image-2.6-flare`, low | 824 | $0.025 | same as medium |
| `gpt-image-2.5-flare`, low | 196 | **$0.006** | nearly the same; chosen default |
| `gpt-image-2`, low | 196 | $0.006 | nearly the same |

1024 px is the smallest size the models accept (512 px is refused). Images
are stored downscaled to 512 px.

| Batch at $0.006 | Images | Estimate |
|---|---|---|
| Own foods without a good photo | ~350 | ~$2 |
| Common NEVO groups (vegetables, fruit, bread, dairy, meat, fish, potatoes) | ~1,000 | ~$6 |
| All NEVO | 2,328 | ~$15 |
| Day-to-day new foods | a few per week | well under a cent each |

## Open decision

How many NEVO foods to generate up front: (a) only foods the owner uses, plus
new ones as they are added; (b) the common groups (~$6); (c) all of NEVO
(~$15).

## Stages

1. Platform `images.generate` with grant, setting, usage record, daily limit,
   offline placeholder and builder docs; tests. (Claude Code.)
2. Food tracker app change through Jarvis (`app_change`): B.1-B.5, checked with
   `app_try` screenshots and its own tests.
3. One-off fill C through Jarvis; owner reviews a contact sheet of the results
   and the unsure list.
4. NEVO bulk generation for the chosen option, after a 20-image check at the
   chosen size/quality.

## Tests

- Platform: grant required; key never exposed to the function; file written
  and served under the app CSP (`img-src 'self'`); daily limit; usage record;
  placeholder in package checks; network-blocked test suite stays green.
- App: search renders a picture or emoji for every row; AH / Jumbo first;
  swap picture writes the chosen image; camera options gone; backups include
  images (or note that they are regenerable).
- Live: one small generation through the installed app before any bulk run.

## Done: first fill of own foods (2026-11-29)

Owner set `gpt-image-2.5-flare` low and a $2 budget for own foods first, then
popular foods. Run by Claude Code with one-off scripts (not yet the platform
call of stage 1):

- Open Food Facts: strict name + brand match on the 608 own foods; 122 found,
  10 rejected by hand (e.g. "rode ui" -> a quiche, "Banaan" -> a banana
  yoghurt), **112 applied** as `image_url` with OFF credit and CC BY-SA 3.0.
- Generated: **309 images** for the most-used unmatched foods, 196 output
  tokens each, **$1.99** at the listed rate; stored as 512 px JPEGs in app
  files `images/gen-<key>.jpg` (10 MB), set as `photo` with credit
  "Generated (gpt-image-2.5-flare)", licence "AI-generated".
- Result: 421 of 608 own foods have a picture, covering 2,126 of 2,310 diary
  entries (92%). The 187 without one were each logged once. The budget ran out
  before any NEVO foods.
- Spot check of the 40 most-used generated images: all recognisable and in the
  webshop style; branded products came out without logos, except the Heinz
  ketchup bottle, which resembles its real label.

## Done: second fill after the full re-import (2026-11-30)

The full Virtuagym history (2022-09-23 onward) added 972 foods without
pictures. Owner set $1 for the most-used ones recently: the 196 picture-less
foods logged since 2025-11-30, ranked by recent then total use. **154
generated, $0.99**; all applied. 1,004 foods (mostly eaten once, years ago)
still have none. Sheet: `.cockpit/food-images-fill-recent.jpg`.

## Pilot (2026-11-29)

10 images, `gpt-image-2.6-flare`, 1024 px, medium, JPEG: halfvolle melk,
witbrood, uitsmijter, tosti, nasi kip, spaghetti bolognese, banaan, Griekse
yoghurt, friet, kroket. All ten were clean, realistic white-background
webshop-style photos with no text or logos; 4-6 s each, 1,449 output tokens
each. Contact sheet: `.cockpit/food-images-pilot/contact-sheet.jpg` (not in
git).

Cheaper comparison (same day, 4 foods each: witbrood, uitsmijter, banaan,
kroket): `gpt-image-2.5-flare` low and `gpt-image-2` low gave nearly the same
look at 196 tokens (~$0.006, about 1/7 of the pilot). Sheet:
`.cockpit/food-images-cheap/compare.jpg`.

Prompt style used: "Product photo for a Dutch supermarket webshop: the food
alone, centred, on a pure white background, soft even studio light, slight
top-down three-quarter angle, realistic, appetising, sharp. No text, no logos,
no brand names, no hands, no props or table."
