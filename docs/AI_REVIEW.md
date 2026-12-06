# AI Review sources and saved prompts

AI Review defaults to **Recent Match** until a platform administrator saves shared posting periods in Settings → Matching. After that, it opens in **Match · custom dates**, using the company's saved buyer/listing periods. Recent Match remains available: its discovery date filter reads the same import-only match events, company ownership rules, pair statuses and ready stock as Recent Match/export. A message's posting date does not exclude a pair discovered in that date range. The company's analysis window determines which stored messages can produce matches (the default is the current month plus the previous three months).

Choose **Match · custom dates** for independent buyer/listing posting windows. Existing API clients that send posting windows without a `source` retain this manual behavior. New clients should explicitly send `source: "recent"` with `found_from`/`found_to`, or `source: "match"` with posting windows. Dates use Jakarta time. Both directions may show the same pair twice under different people; identical buyer/listing inputs are sent to the model once. The selected pair limit and available pair count remain separate.

Under **Review prompt**, select a saved prompt or write additional instructions. Save multiple named prompts for **My account** (private to that account in the selected company) or **This company** (shared). Only company/platform administrators may change shared prompts. Saved prompts can be updated and deleted; edits to the textarea are used for the next review even before saving. Platform admins can inspect the standard system prompt and decision questions in the same panel.

Each run snapshots the standard prompt/questions and additional instructions. Text models receive the additional instructions in their system message; decision models receive them in each question. **Prompt used** on the run shows the snapshot, which survives edits/deletion of the saved prompt. The custom instructions contribute to the cache version, so a changed prompt requires a fresh review.

API: `GET/POST /ai/prompts`, `PUT/DELETE /ai/prompts/{id}`. Review estimates/runs accept `custom_prompt` or `prompt_id`; a saved ID is resolved within the requesting account and company before the run is queued. The database table is created idempotently by `api/schema.sql`.

Regression tests: `api/test_review_sources_prompts.py` uses an isolated PostgreSQL database and fake OpenRouter responses. No paid model calls are needed.

## Shared default posting periods

The first panel in Settings → Matching lets the platform administrator set independent listing and buyer posting periods for the current company. Both Matching and new AI Review forms use them on entry. Users can change their current filters without changing the shared defaults. Direct links to a specific ID or sales phone retain their full history. Saving defaults does not reprocess matches or start an AI run.

`GET /company/settings` returns `matching_filter_defaults` (null until configured). Platform admins may write it with `PUT /company/settings`, for example `{"matching_filter_defaults":{"listing_period":"last_1_month","buyer_period":"last_3_days"}}`. Both fields are required; unsupported presets are rejected. Company admins and members can read the values but cannot write them. The existing tenant context scopes reads and writes; the payload never accepts a company ID.

Allowed presets: `today`, `today_yesterday`, `last_3_days`, `last_7_days`, `last_14_days`, `last_1_month`, `last_3_months`, `all`. Day ranges include today in WIB (3 days = today and the previous 2 days). Month ranges count back by calendar months, clamping to the last valid day. Actual dates are calculated when the page opens, so saved defaults do not become fixed historical dates. An unset value preserves each page's earlier defaults. Deploy API, worker and UI together; the schema adds a nullable JSONB column without changing existing company selections.

## District rule (3 December 2026, prompt `review-v7`)

A local paid test recommended a house in Jemur Andayani – Siwalankerto for a buyer who asked for "area sekitar Jl. Kartini Surabaya", calling them "relatif dekat". COMPANY KNOWLEDGE was complete for the pair (company radius 4 km and tolerances, 692 clusters and 4114 distances of the location table, 24 glossary terms), but none of the three places is in Konig's location table or glossary, so it gave no distance, and point 4 had no rule for another district of the same city. Point 4 now says: when the buyer names a district, street area or neighbourhood inside a city, the same city alone is not enough; another district fits only when COMPANY KNOWLEDGE gives a distance within the company radius ("Need buyer approval"), otherwise a clearly different district is a reject (not "Need buyer approval", not "unsure"), and the AI never estimates distances or calls areas "dekat" on its own. `review-v6` never reached production; `review-v7` keeps all of it and gets a new cache version, so no `review-v6` answer is reused. `XM_AI_REVIEW_PROMPT=review-v5` still gives the exact `review-v5` prompt (the new sentence is removed with the size cap; hash pinned). To let such pairs through as nearby alternatives, add the places and their distances in Settings → Words & places.

## Texts cut at "hubungi" (3 December 2026)

A local paid test recommended a 182 m2 plot in Bukit Palma (Citraland) for a buyer who asked for **Kota Batu, about 1000 m**. The AI never saw those lines: the prompt text drops the sender's signature with `split_contact` (parser), which took "bisa hubungi sy." in the first sentence for a contact heading and dropped everything after it. `prompt_text` (AI Review only; the parser and the matching engine are unchanged) now sends the whole text, without phone numbers and links, when the part `split_contact` cut off still holds request or listing words (lokasi, luas, LT/LB, harga, budget, kamar, SHM, cari, jual/sewa, m2, jt, check marks …); agency taglines ("JUAL | BELI | SEWA | KPR") and contact headings ("Info & Survey Lokasi") do not count. On 4000 Konig messages 10 texts change, all of them with real content (a budget, a price, selling points, a request list); agent names in those few texts can reach the prompt, phones and links never do. Changed texts get a new cache key, so those pairs are reviewed again; every other pair keeps its key. The engine still finds such pairs (here as `custom`, without the buyer's city and size); by owner decision the engine stays as it is and AI Review, which now reads the whole request, rejects them.

## Parallel batches and one download per start (3 December 2026)

The matching engine stays the company default; only AI Review changed. A manual start is reviewed as several batches at the same time, and the page offers one download when every batch has finished.

- **Planning at start.** The pairs are counted once (same filters, same Memory Matching), then the Sales watchlist is read: every number with an AI Review preference (a tolerance, a strict switch or a custom prompt; the buyer's sales first, else the listing's) gets its own **special batch** with its own prompt ("Sales <name>", as described in the next section). The remaining pairs follow the company setting and are split into `XM_AI_REVIEW_BATCHES` **company batches** (default 4, clamped to 1–5) of about equal size, each a stretch of the review order ("Company batch 1" … "Company batch N"). Pairs with the same texts (for example both directions of one pair) stay in one batch, so they are sent once and an override covers both directions. Fewer distinct texts than N gives fewer batches. Every batch is a run (`xm.ai_review_runs`) sharing `payload.batch_group`; the payload adds `batch_kind` (`company` or `sales`). **One start still costs one credit** (charged on the first batch). The estimate's `sales_batches` lists every batch with `label`, `kind` and `pairs`.
- **Parallel processing.** The worker's review thread (`review_loop` in `api/ai_review.py`; `api/worker.py` is unchanged) works on up to `XM_AI_REVIEW_RUN_SLOTS` runs at a time (default 8), one chunk of 8 pairs each, so the batches of a start run together instead of one after another. Every OpenRouter request passes a worker-wide cap, `XM_AI_REVIEW_MAX_REQUESTS` (default 16 at a time over all companies). **Fair between companies:** each free slot goes to the company with the fewest runs in progress (then the oldest start, its batches in order), so one company's big start cannot hold every slot while another company's run waits.
- **Stops.** A key-level stop (401, 402, deleted or unreadable key, or every request of a chunk refused with the same client error) stops **every batch of the start** with the same error; requests of other batches that were not sent yet stay pending instead of being paid for. Cancelling the review (from any batch) cancels every batch of the start.
- **One review on screen.** The review list shows a start once (its first batch, with `start` = the counts of every batch). The review page shows the overall progress (done/total over all batches), the status of the whole start, and a breakdown per batch (label, status, progress, approved count); a batch can be picked to see only its pairs, and each pair card names its batch. Overrides apply to both directions of a pair within the whole start.
- **One download.** "Export AI-approved" is enabled only when every batch has finished (no batch queued or running) and covers the whole start in **one ZIP** (`GET /ai/review-runs/{id}/export-start`): the company batches merged into one set of per-person PDFs (under `Company/`), each special batch in its own folder named by the sales (`Sales-Sari/`). "One PDF per part" (`output=single`) gives one PDF per part in the ZIP (`Company.pdf`, `Sales-Sari.pdf`). A start of one batch gets the same files at the top of the ZIP. Before then the endpoint answers 409. The per-batch export (`GET /ai/review-runs/{batch id}/export`) stays as a secondary button per batch.
- **Retry AI Review.** A review that stopped, was cancelled or finished with pairs left unanswered (pending or failed) shows **Retry AI Review** on its Progress panel (it replaces the old refresh icon; the page refreshes itself while the review runs). A modal asks to confirm ("This uses 1 AI Review credit", Cancel | Confirm; the platform admin is not charged). `POST /ai/review-runs/{id}/retry` (any batch) puts the failed pairs of every batch back to pending, queues those batches again with the company's **current default key** (so a key added after a "could not be decrypted" or 401 stop is used), counts one credit (on the first batch: `credits_charged` + 1, `retries` + 1) and returns the review. Pairs are not counted again and answers already given stay. 409 while the review runs or with no credits left, 400 when every pair has an answer or for an External AI Review import.
- **API.** `GET /ai/review-runs/{id}` (any batch) and `POST /ai/review-runs` add `batches` and `start` (`status`, `finished`, `error`, `batch_count`, `credits_charged`, counts, cost). `GET /ai/review-runs/{id}/results` returns the pairs of every batch (each with `batch_label`); `?part=<batch id>` narrows to one batch. All additive.
- **Ignore Memory Matching** works across all batches: the scan runs once before the split, every batch stores `ignore_reviewed`, and the pairs of every live batch stay reserved for other starts.
- **Rollback.** `XM_AI_REVIEW_BATCHES=1` brings back the flow before this change: one company run ("Company setting") plus the special sales runs, reviewed one run after another by the old loop (`process_next_review`). `XM_AI_REVIEW_PROMPT=review-v5` also turns parallel batches off, so it keeps behaving exactly as on main (one run per start). Set them on the API and the worker, then restart both. Runs already queued keep their batches.
- **Not changed / out of scope.** The matching engine and parser (`matcher.py`, `matching_rules.py`, `location_index.py`, `matching_scope.py`, `parser.py`). The candidate scan at start is still slow for big companies (about 3.6 minutes locally for Konig); batches only speed up the review after it.

Regression coverage: `test_jev_review.py` `ParallelBatchTests` (settings clamp and split; company + sales batches, one credit, one list entry, 409 before the end, results per start and per batch, one ZIP with `Company/` and `Sales-Sari/`; batches overlapping in time and the request cap holding; a 401 stopping every batch; fair picks between companies; Ignore Memory Matching and cancel over every batch; both rollback switches; retry after a stop with a new default key, one credit, 400/409/403). The other AI Review tests run with `XM_AI_REVIEW_BATCHES=1` and cover the one-run flow.

## Strict mode, custom prompt per sales and the size cap (3 December 2026, prompt `review-v6`)

Some sales people need exact matches: a buyer who asks for Sidoarjo must never get a Kota Batu listing, and "LT 1000" must never get LT 12.000. Until now this needed a saved "Additional instructions" prompt picked by hand per run.

**Size cap for every pair (all sales, all companies).** Point 6 used to say a larger listing is fine unless the buyer set a maximum. Now, when the buyer states no maximum, the cap is the largest size the buyer named (a single number or a minimum) plus the "above" tolerance of the Tolerances line (`land_up_pct` for LT, `building_up_pct` for LB: the sales number's preference when set, else the company's Warm allowance, 15 % by default). With 15 %, "LT 1000" or "min LT 1000" allows at most 1.150 m2. Larger than the cap = reject, and the reasons give the cap. A stated maximum keeps its tolerance; the approximate-size and below-minimum rules are unchanged. The Tolerances line now reads "… up to 15 % above a stated maximum, or above the stated size when there is no maximum". **Expected effect:** pairs such as "min LT 200" against an LT 300 listing, recommended before, become reject. The matching engine (`api/matching_rules.py`) is unchanged, so it still finds those pairs; AI Review now rejects them. The version bump means no cached answers are reused.

**Strict mode and custom prompt per sales number.**
- **Where.** Settings → Sales watchlist → **Edit preference** (a modal that scrolls inside): section "Strict mode" with two switches, and "Custom AI Review prompt for this sales" (textarea, up to 4000 characters). Off / empty by default. The watchlist row summary shows "Strict location", "Strict size" and "Custom prompt" next to the tolerances.
  - *Strict location:* the listing must be in the city/regency the buyer named; another city or regency is always a reject (Sidoarjo ≠ Kota Batu / Malang / Pasuruan / Mojokerto). Inside it, COMPANY KNOWLEDGE decides: the named area or cluster fits; another cluster fits only when the location table calls it a nearby alternative within the company radius (km in the reasons, the usual "Need buyer approval" issue). Farther than the radius, or not established by the location table and not clearly inside the named area = reject. Areas the buyer allows ("bisa luar …", "atau dekat …", "tidak harus …") still fit.
  - *Strict size:* a single number is a target, so the "below" tolerance applies under it as well as the cap above it (with 15 %, "LT 1000" = 850–1150 m2); "min X" = X − below to X + above; a range a–b = a − below to b + above; outside = reject.
- **Which sales counts.** The same sales number whose tolerances apply (`tolerance_for`): the buyer's sales first, else the listing's sales. A number with only strict mode or a custom prompt also counts as "has a preference"; its tolerance numbers then follow the company setting. **One number decides the whole pair:** when the buyer's sales has any preference (even only a price tolerance), the listing's sales strict mode, tolerances and custom prompt are not applied to that pair, and the pair is reviewed in the buyer's sales batch. The Edit preference modal says so. Under the `review-v5` rollback a number with only strict mode or a custom prompt is no preference at all (the listing's sales tolerances apply again, as before review-v6).
- **On top of the company knowledge.** Every strict rule and custom prompt is added on top of the COMPANY KNOWLEDGE block (company settings and tolerances, places, distances, radius, glossary), never in place of it.
- **Prompt.** COMPANY KNOWLEDGE gets `Strict location: yes (preference of the buyer's sales): …` and/or `Strict size: yes (…): …`. The system prompt of that pair gets a "Sales strict mode" block after the standard rules, then the run's Additional instructions, then `Custom AI Review prompt for this sales:` with the sales number's text. Pairs whose sales has none of this get the standard `review-v6` prompt with no strict lines and no custom prompt.
- **Cache.** The switches and the custom prompt are part of `input_hash`; a change gives a fresh answer. Pairs without them keep the earlier key shape.
- **Audit.** `ai_reviews.hints.knowledge.tolerances` keeps `strict_location`, `strict_size` and `review_instructions` when they applied.
- **API.** `GET /stock/overview` adds `strict_location`, `strict_size` (false) and `review_instructions` (null) to each tracked number's `preferences`. `PUT /stock/tracked/preferences` accepts the same three fields (blank text is stored as null; over 4000 characters, counted after trimming, = 422). The tolerances are always written (null = company setting); the strict switches and the instructions are written only when the body sends them, so an old browser tab or a client that sends only tolerances leaves them as they are. An empty `preferences` object (`{}`) still resets everything to the company's settings.
- **One review per sales with a preference.** When a manual run starts, its pairs are split: the pairs with no sales preference stay in the first review ("Company setting"), and each sales number with an AI Review preference (any tolerance, a strict switch or a custom prompt; the buyer's sales first, else the listing's) gets its own review, "AI Review · Sales <name>", with its own rules. The parts are created with their own timestamps (`clock_timestamp()`), so the worker and the run list keep "Company setting" first. (Since parallel batches, the parts of a start are shown, cancelled and downloaded as one review; see the section above.) Each part could be opened and exported on its own (the export file is named `Saran-AI-Disetujui-<part label>`, for example `Saran-AI-Disetujui-Sales-Sari.zip`); the run page links the parts and shows the sales rules. **The parts of one start share one credit** (charged on the first part), so splitting costs nothing extra. The estimate lists the parts (`sales_batches`); `POST /ai/review-runs` and `GET /ai/review-runs/{id}` add `batches` (every part, first first) and the run payload adds `batch_group`, `batch_index`, `batch_count`, `batch_label` and `sales_batch` (phone, label, tolerances, switches, custom prompt, rules text). A company without sales preferences gets one review with none of these fields, exactly as before.
- **External batches (`external-v2`).** `POST /ai/external-batches` now sends, per candidate, `knowledge` (the structured company knowledge of the pair, without the sales phone and without the custom prompt text, which is in the batch's `sales`) and `knowledge_text` (the rendered COMPANY KNOWLEDGE block), and per batch `prompt_version`, `system_prompt` (the standard prompt), `label` and `sales` (that sales number's tolerances, switches, custom prompt and a `rules` text to append after the standard prompt). Pairs of a sales number with a preference are saved as their own batch; the response is the first batch ("Company setting" when it has pairs) and `batches` lists every batch of the request (read the others with `GET /ai/external-batches/{id}`, import results per batch). Without sales preferences there is one batch and `batches` is null. All fields are additive; `external-v1` batches (no `prompt_version`) stay readable and importable and keep `external-v1` on their run. Schema: `prompt_version`, `batch_group`, `sales` on `xm.ai_external_batches`.
- **Rollback without a deploy.** Set `XM_AI_REVIEW_PROMPT=review-v5` on the API and worker and restart them: new runs use the `review-v5` system prompt (kept as `SYSTEM_PROMPT_V5`, hash pinned in a test), the old Tolerances wording, no strict lines or sales custom prompt, the `review-v5` cache key and no split per sales, so `review-v5` cached answers are reused again. Runs already queued keep what they were planned with. Unset it (default `review-v6`) to switch back. External batches stay `external-v2` (company knowledge per pair) and report the standard prompt in use.
- **Not covered.** Decision models (`jev-d2`) do not read COMPANY KNOWLEDGE, so neither the cap line nor strict mode reaches them. Not yet measured with the paid eval.
- **Deploy.** Additive: `strict_location` and `strict_size` (boolean NOT NULL DEFAULT false) and `review_instructions` (text, check ≤ 4000 named `tracked_sales_review_instructions_len`) on `xm.tracked_sales`, created by `api/schema.sql`. Deploy API, worker and UI together.

Regression coverage: `test_jev_review.py` (a start split per sales: labels, one credit, own rules in the prompt, same request_id; no split without preferences), `test_external_ai_review.py` (knowledge per pair, batch per sales, external-v1 still importable), `test_review_context.py` (`StrictModeTests`: size cap in the standard prompt and Tolerances line, precedence, knowledge lines, cache key, no strict lines or custom prompt for other pairs, prompt order, 4000-character prompt), `test_review_tracker_update.py` (save, read back, blank text, 4000/4001 characters, clear).

## Ignore Memory Matching and the people picker (3 December 2026)

- **Ignore Memory Matching.** AI Review → New review has a checkbox (off by default). Off: pairs that an earlier review already checked are skipped, as before. On (`ignore_reviewed: true` in the body of `POST /ai/review-runs` and `POST /ai/review-runs/estimate`): those pairs are taken again in a new run, so their AI-approved pairs can be exported again. The Matching tracker is unchanged. Answers with the same model, prompt version and `input_hash` are reused with no AI cost (the review still counts as one credit for a company account; the estimate shows `cached` and `to_call`). **Limits:** the cache key covers the pair texts, tolerances, strict mode and custom prompts, not the glossary, the location table or the distances, so after editing those the reused answers are not read again (change the prompt or a sales preference to force a new reading, or wait for a prompt version change). With a pair limit (`max_pairs`), the pairs are taken in review order, so already checked pairs can use the limit before never-reviewed ones.
- **`GET /ai/review-people`.** The Sales watchlist at once (`{group_by, groups}`; `groups` is null for the sender grouping), so the "Only some sales contacts" picker opens without waiting for the export plan. The picker shows a checkbox per person, Select all / Unselect all on top, and the pair counts when the plan arrives; the order of the watchlist stays. If this call fails the picker waits for the plan and shows the error until the plan has loaded. Export → Clear is now "Unselect all".

## Buyer sizes and strict locations read by the parser (3 December 2026)

Changes in `api/parser.py` (no schema change; documents change only after a reindex): "minim 2000- 2500", "min 700 m² - 1200 m²", "min 250an-300an", "minimal 2000 s.d / hingga / sampai dengan 2500" keep the upper end (a price, a count or a number more than 30 times the minimum after "min A -" is not an upper end: "LT min 100 - 200 jt"); "LT 3000 m2 - 5000 m2" is a range, not 3000; "minimum / maximum / maksimum" are bounds; numbers written for lebar / panjang are not the area ("LT 5000 ┃ lebar 40-50" = 5000). Strict location: "tdk / tidak / gak / ga / nggak harus <kota>" and "tidak hanya <kota> saja" are not strict, a real "harus <kota>" after a negated marker on the same line still counts; "bisa / boleh luar <kota>" lifts the strictness of the place it names (without a place, of the whole line), while a refusal ("tidak bisa luar sidoarjo") and "luar biasa" do not. The matching engine itself is unchanged (`location_index.py` and `matching_rules.py` as on main): its fallback strict check on the request text still reads "harus di" as strict. Re-parsing the 38,609 buyer documents of the three local companies with these rules changes the sizes of about 1,100 of them (almost all gain an upper end) and the strict flag of 2.

**Matching engine, not changed here.** A buyer size with a minimum and no maximum is open above in `matching_rules.band` / `hot_band`, so after a reindex a listing far larger than the buyer needs can still be Hot (the 43 Konig buyers that moved from exact "300/300" to "min 300", for example). AI Review v6 caps it (point 6); the matcher does not. See PERF_PHASE1.md for the recommendation.

## Forced matches fixed (2 December 2026, prompt `review-v5`)

An owner check of two AI-Approved exports (80 approved pairs, 23 PDFs) found 19 pairs a careful agent would not send. The causes:
- a buyer refusal read as silence ("ga mau daerah dalam komplek hunian" against a ruko in "Wisma Kedung Asem Indah");
- another city offered as a "Need buyer approval" alternative (Kota Batu buyer, Surabaya or Sidoarjo listing; Pasar Kemis buyer, Sedati listing);
- a use the listing cannot serve: a daily villa against a yearly lease, a luxury house for a "rumah jelek / hitung tanah" buyer, a house for an office;
- prices written without a unit ("Harga Sewa : DM (575)") treated as unknown, so pairs far over the budget passed.

The engine does not parse those DM prices either.

The prompt now has:
- **Point 2, use.** The listing must be able to serve the use the buyer states.
- **Point 3, exclusions.** A refusal of anything (komplek / perumahan / cluster, tusuk sate, hook, gang …) is a reject when the listing's own words show it, including its name or address ("Perumahan …", "Wisma … Indah", "Griya …", "… Regency", "dalam cluster", "one gate"). Silence stays an issue.
- **Point 4, another city.** A listing in another city or regency than the one the buyer named is a reject.
- **Point 5, unit-less prices.** The unit is read from the listing around the price (sale or rent, type, LT/LB):
  - sale: a small number is miliar, hundreds are juta;
  - rent: juta per year;
  - a small decimal for a big building or land is miliar per year.

  The price is then compared with the budget. Only "DM" with no number is an unknown price.
- **Point 6, approximate sizes.** "± 1000 m" is the size needed.
- **Decisions.** A reason that admits a hard failure must end in "reject".

The prompt grew from about 8.8k to 12.4k characters (roughly +1k input tokens per pair).

Measured with Claude Sonnet standing in for the review model, on the 80 exported texts (no company knowledge), against an independent grader:
- old prompt: agreement 69/80, caught 8 of the 16 pairs the grader rejects;
- new prompt: agreement 77/80, caught 14 of 16; none of the 26 pairs the grader recommends became a reject.

The two left are a buyer region with example areas (kept on purpose: "Need buyer approval") and a floor count the listing does not state (silence).

**Measured on GLM 5.3 Flash** (production default), on the same 80 texts without company knowledge ($0.09 in all):
- **old prompt:** caught 11 of the 16 pairs the grader rejects; rejected 2 of the 26 it recommends.
- **first review-v5:** caught 13 of 16; rejected 1 of 26.

GLM was not consistent with the first version: the same Wisma Kedung Asem ruko was rejected in one pair and passed in the other, and one pair was rejected with only positive reasons. Three lines were added:
- a worked example of the komplek refusal;
- "when the buyer names no area at all, any area fits";
- "when no reason names a failed requirement, the decision is not reject".

The final prompt, run twice on the 27 problem pairs, caught 16 and 14 of the 16. Some borderline "maybe" pairs (another cluster the buyer did not name) flip between runs; with COMPANY KNOWLEDGE in production the distance decides those. The other 53 pairs were not re-run with the final three lines, which only make a reject harder. Input grows from about 2,500 to 3,550 tokens per pair. The version bump means `review-v4` answers are not reused.

## AI Review preferences per sales number (2 December 2026, prompt `review-v4`)

- **Where.** Settings → Sales watchlist, and the "Manage sales numbers" dialog on Sales stock: each number has an **Edit preference** button that opens a dialog (company admins only; members see the summary, for example "AI Review: Price +20% · LT −7,5%"). Five fields, in %: price above the budget, land area below / above, building area below / above. An empty field follows the company's Warm allowance (Settings → Matching). "Clear all (use company setting)" empties every field; Save then stores it. There is no "price below" field: AI Review treats a cheaper listing as fine anyway.
- **Who uses it.** Only AI Review. The matching engine keeps the company setting, so Hot/Warm/Custom and the pairs found do not change and nothing needs reprocessing. A preference wider than the company setting cannot add pairs (the engine never finds pairs beyond the company allowance); the form warns about this and points to Settings → Matching.
- **Which preference counts for a pair.** The buyer's sales number first (if it is on the watchlist and has at least one preference set), else the listing's sales number, else the company setting. A number's fields that are not set take the company value. The sales numbers come from the signature phones of the two messages (`contact_phone`, then `contact_phones`).
- **Prompt.** COMPANY KNOWLEDGE gets one line, for example `Tolerances (preference of the buyer's sales): price up to 20 % above the budget ceiling (Hot from 80 % of the budget); land area down to 15 % below a stated minimum …`. It never shows the phone number or name. The system prompt now takes the price and size reach from that line instead of the fixed 15 % (price) and 10 % (sizes) of `review-v3`. Behaviour change: with the default company setting (15 % everywhere) a listing up to 15 % smaller than the buyer's minimum is now "recommend" with an issue (was 10 %).
- **Cache.** The tolerance numbers are part of the cache key (`input_hash`), so the same two texts with another preference get their own answer; two sales numbers with the same numbers share it. The version bump to `review-v4` means `review-v3` answers are not reused.
- **Audit.** `ai_reviews.hints.knowledge.tolerances` keeps the values used, the source (`company`, `buyer_sales`, `listing_sales`) and the phone whose preference applied.
- **API.** `GET /stock/overview` adds `preferences` to each tracked number (null = company) and `company_tolerances`. `PUT /stock/tracked/preferences` with `{"phone": "62812…", "preferences": {"price_up_pct": 20, "land_down_pct": null, …}}` saves them (0–100, null clears; 404 for a number not on the watchlist; 'settings' permission). Replacing the list, renaming or correcting a number keeps its preferences.
- **Deploy.** Additive: five nullable columns on `xm.tracked_sales` (created by `api/schema.sql`), no data migration. Deploy API, worker and UI together. Not yet measured with the paid eval.

Regression coverage: `test_review_context.py` (company default, buyer-then-listing order, field-by-field fallback, prompt line without phone, cache key), `test_review_tracker_update.py` (preferences API, permissions, tenant isolation, kept on rename/replace), `test_jev_review.py` (a watchlist preference reaches the prompt, other pairs keep the company setting).

## Monthly credits and the company view (2 December 2026)

Replaces the one-off 40 credits below.

- **100 credits per company per month.** The balance refills to 100 on the 1st of each month (Jakarta time). Unused credits do not carry over, so the balance is never above 100. 1 manual review = 1 credit, as before.
- **100 pairs per review for company accounts.** Company admins and team members have no "Most pairs" field. The server caps their `max_pairs` at 100 even if a request asks for more. The platform admin keeps the field (1 to 2,000) and is not charged.
- **No model or prompt choice on the company side.** Company accounts do not see the model picker, the model name (run list, run page, Match badge), the prompt version, the "Review prompt" picker (saved and custom prompts) or the run's "Prompt used" section. Their runs from the page use the standard instructions. Their runs use the default model (`z-ai/glm-5.3-flash`). Only the super admin's runs change the company's last-used model. The API still accepts any model on the list, so existing integrations keep working.
- `GET /ai/credits` returns `total` (100), `used` and `remaining` for this month, `cost_per_run`, `max_pairs` (100) and `resets_at` (next 1st, 00:00 WIB).
- Storage: `app_preferences.ai_review_credits_used` now counts the month in the new nullable column `ai_review_credits_month` (first day of that month). A row from an earlier month, or with no month yet, counts as 0 used. After deploy every company therefore starts with a full 100. The first charged run of a new month sets the count to 1.
- Deploy: additive (one nullable column, created by `api/schema.sql`). Deploy API and UI together.

Regression coverage: `test_review_tracker_update.py` (monthly refill without carry-over, WIB month boundary, 100-pair cap for company accounts, admin limit and model unchanged, last credit under parallel requests).

## Manual review credits (17 November 2026)

- Default model: `z-ai/glm-5.3-flash`. Default `max_pairs`: **100** (the existing configurable maximum stays 2,000).
- Each company starts with **40 shared credits**. No automatic reset is configured. Historical runs before this update do not consume the new balance. *(Replaced on 2 December 2026 by 100 monthly credits, above.)*
- A successfully queued manual run from a company account consumes **1 credit**, regardless of its pair count or cache hits. An estimate, empty selection, invalid key or rolled-back transaction consumes none. Once queued, a later failure/cancellation does not refund the credit.
- Platform administrator and internal automation runs are exempt. `GET /ai/credits` returns `total`, `used`, `remaining`, `cost_per_run`, `resets_at` and `unlimited`.
- The UI shows remaining credits, the one-credit start action and credits charged in run history. Company accounts see credits in place of token/currency estimates.
- `POST /ai/review-runs` accepts an optional UUID `request_id`. Repeating that ID within the company returns the existing run without charging again. The UI keeps the ID for a retry of the same submission. A per-company transaction lock serializes credit checks and run creation, including simultaneous requests from separate accounts/tabs.
- Deploy API, worker and UI together. The idempotent schema adds `app_preferences.ai_review_credits_used`, `ai_review_runs.request_id`, and its unique company/request index. No existing review data is removed.

Regression coverage: `test_review_tracker_update.py` includes quota exhaustion, request retry, parallel use of the final credit, tenant isolation and PDF timestamps. Database-backed tests require `XM_TEST_DATABASE_URL` targeting a disposable PostgreSQL database.

## Model list, form-first start and company knowledge (2 December 2026)

- **Model list.** AI Review no longer downloads the OpenRouter catalogue. The list lives in `xm.ai_review_models` (created by `api/schema.sql`, seeded with the default `z-ai/glm-5.3-flash` only). `GET /ai/models` returns it as `presets` (default first; `models` stays empty for older clients). The platform administrator (super admin) pastes a model ID or openrouter.ai link: `POST /ai/models/check` asks OpenRouter about that one model (`GET /models/{id}/endpoints`) and returns availability, name, provider count, median price, context and JSON mode; `POST /ai/models` adds it after checking again; `DELETE /ai/models/{id}` removes it (never the default). Estimates and runs refuse a model that is not on the list (HTTP 400). Decision models (output `decisions`) and image/audio models cannot be added; runs made with them stay readable.
- **Form-first start.** The form no longer counts pairs while it changes. `POST /ai/review-runs` with `Accept: application/x-ndjson` streams `{"progress": n}` lines while the pairs are counted, then `{"progress": 100, "run": {...}}`, or `{"error": "...", "status": 400}`. Without that header it answers as before (HTTP 202 with the run). The super admin can still ask for **Estimate cost**, which streams the same way (`estimate` instead of `run`).
- **Company knowledge (prompt `review-v2`).** Every text-model pair carries a `COMPANY KNOWLEDGE` block built by `api/review_context.py`: the location-table places each text names (cluster and development), the location relation from the engine (same cluster, inside area, nearby alternative with km, not confirmed) or from the table's neighbour distances, the company radius (`match_settings.location_radius_km`), whether the buyer insists on the location, exclusions, and at most 12 glossary or location aliases found in the two texts. It is stored in `ai_reviews.hints.knowledge` for audit. The system prompt accepts a nearby alternative within the radius unless the buyer insists on the location or excluded it, and asks for the issue "Need buyer approval: lokasi alternatif <km> km dari <cluster>". The new prompt version means earlier answers are not reused for new runs.
- **Bounded reasoning.** GLM 5.3 Flash and DeepSeek V4.1 Flash are reasoning models; unbounded, their thinking used all 2,000 output tokens and left an empty answer, saved as "unsure" (18–24% of production answers before this change). Every chat request now sends OpenRouter's `reasoning: {"effort": "low"}` (env `XM_AI_REASONING_EFFORT`, empty to send none). Measured on 587 production pairs: no empty answers, about 370 output tokens per pair.
- **Prompt `review-v3` (admin corrections).** The Phase C eval showed where the AI kept disagreeing with admin corrections. The prompt now says: a requirement the listing does not mention is an issue, never "unsure" or "reject"; up to about 15 % over the budget ceiling and up to about 10 % under a stated minimum size are within reach (with an issue), unless the buyer marked that limit strict (since `review-v4` these numbers come from the company setting or the sales preference, above); no budget ("mengikuti", "menyesuaikan") never blocks; a larger size is fine; when the buyer names a region and then example areas, another area in that region needs buyer approval but fits; furnishing, condition and lease terms are negotiable unless the buyer insists and the listing says the opposite; local terms TS (tusuk sate), hook, BU (butuh uang), "no barat" (facing), KT 3+1; unknown abbreviations are never read as a requirement. "Unsure" is kept for pairs whose purpose, unit type or area cannot be judged. Measured on the same 587 production inputs (GLM 5.3 Flash, $0.19): agreement with the 331 admin-corrected pairs rose from 65 % to 85 %; "unsure" fell from 54 to 6 on that set and from 33 to 0 on the 261 nearby pairs. Caveat: 328 of the 331 corrections were "recommend", so this set measures missed recommendations, not wrong ones. A sample of the 37 nearby pairs that moved from reject to recommend was mostly reasonable, with a few too lenient (a buyer who refused something the listing states). Decision (2 December 2026): a listing that does not name its tower stays "recommend" with an issue to check the tower, even when the buyer wrote "only tower A and C"; a listing in another tower is rejected. The version bump means earlier answers are not reused.
- **Deploy notes.** Additive: one new table, no data migration. A company's last model that is not on the list falls back to the default. Integrations that send another model ID get HTTP 400 until the super admin adds that model.

Regression coverage: `test_jev_review.py` (model list, streamed start, prompt), `test_review_context.py` (knowledge block), `test_report.py` (PDF Custom heading).

### Places from Words & places (3 December 2026)

A company glossary place that only repeats its own name ("kapas krampung" = "kapas krampung") used to be dropped from
COMPANY KNOWLEDGE. It is now sent when it has a parent area: `"dr. soetomo" = dr. soetomo (location, inside surabaya
pusat)`. Entries without a parent that only repeat the word are still left out (`prompt_glossary` in review_context.py).
Built-in places are sent as the area tree below.

### Area tree in COMPANY KNOWLEDGE (3 December 2026, review-v7 only)

The parser's built-in Surabaya areas (Tunjungan, Darmo, Kertajaya, Manyar, Rungkut, Jemursari, Siwalankerto…) plus the
company's own places were known to the engine but never reached the AI. `Knowledge.area_facts` now reads up to 4 places
per side with `Places.recognize` and sends their chain, e.g. `- buyer: jemur andayani → kecamatan wonocolo → surabaya
selatan → surabaya`, and, when both sides lie in known Surabaya kecamatan, one line: same / neighbouring (bordering, not a
distance) / different kecamatan that do not border each other. Names the built-in tree finds too generic for free text
(e.g. "merr") count only when the company adds them in Words & places. A located glossary term already shown in the tree
is not repeated. `XM_AI_REVIEW_PROMPT=review-v5` sends no area tree (the v5 knowledge stays the same).
Regression: `test_review_context.KnowledgeTests.test_area_tree_of_a_pair`.
Regression: `test_review_context.KnowledgeTests.test_located_places_reach_the_prompt`.

### review-v8 (3 December 2026)

From the first production run of review-v7 (100 pairs, about 6 wrong recommends). Prompt additions: a buyer text that is
itself an offer is a reject ("Teks buyer adalah listing"); bordering kecamatan in the area tree is not a distance, and
"dekat / tetangga / berbatasan / tidak jauh" are no reason to recommend without a company distance (examples Cempaka /
Mawar / Pregolan vs Kertajaya Indah, Medokan Asri vs Rungkut Mapan); a landmark preference inside a named region and
"di raya X" become "Need buyer approval" issues; point 11 covers strict "wajib" sizes, uses an industrial estate or a
small cluster house cannot serve, and reasons for "unsure". `XM_AI_REVIEW_PROMPT=review-v5` still gives the exact v5
prompt; earlier answers are not reused because the version changed.

### OpenRouter connections: IPv4 first (3 December 2026)

On production a model check ("Check availability") took 39.7 s while OpenRouter answers in under a second: the server's
IPv6 route to OpenRouter only times out (two IPv6 addresses × 20 s), and every new urllib connection paid that before
falling back to IPv4. That includes every AI Review chat request. `http_json` now connects to IPv4 addresses first, each
with a short connect timeout (`XM_OPENROUTER_CONNECT_TIMEOUT`, default 5 s), then IPv6. Through a proxy the standard
connection is kept. Rollback: `XM_OPENROUTER_IPV4_FIRST=0`. Tests: `test_review_context.IPv4FirstTests`.

### review-v9 (4 December 2026)

Apartment unit types are hard: a studio is not a 1BR or 2BR, a 1BR is not a 2BR, and "2 BR jadi 1" needs at least a 2BR
(production pair: Puncak Dharmahusada 2BR request vs a 24 m2 studio was recommended). A larger type is an issue.

## Pemilihan pasangan untuk satu start (6 Des 2026)

Masalah di data production 6 Des: satu pesan bukan properti yang terbaca sebagai buyer memakan 26 dari 100 pasangan RayWhite, dan
pasangan yang lokasi buyer-nya tidak dikenali engine ("requested location not confirmed") hanya direkomendasikan AI 17% (RayWhite)
dan 7,5% (Konig), dibanding 57% dan 68% untuk yang lokasinya dikenali.

Urutan scan lama (Hot, Warm, Custom; sumber terbaru dulu; semua pasangan satu sumber) tetap dipakai untuk membaca kandidat, tetapi
sekarang dibaca `XM_AI_REVIEW_POOL` × `max_pairs` pasangan (default 4×), lalu `ai_review.prioritise` mengurutkannya:

1. Hot dan Warm, semuanya.
2. Custom yang lokasinya dikenali engine, paling banyak `XM_AI_REVIEW_BUYER_CAP` pasangan per pesan buyer (default 5).
3. Custom yang lokasi buyer-nya tidak dikenali engine, dengan batas per buyer yang sama.
4. Pasangan yang ditahan langkah 2, lalu yang ditahan langkah 3. Seorang buyer mendapat lebih dari batasnya hanya kalau tidak ada
   pasangan lain yang tersisa.

Di dalam satu langkah urutan scan dipertahankan. Tidak ada pasangan yang dibuang: yang tidak di-review sekarang tetap tersedia untuk
start berikutnya. Batas dihitung per teks pesan buyer, di kedua arah (Listing → Buyer dan Buyer → Listing).

- `estimate.selection` melaporkan `mode`, `buyer_cap`, `pool`, `over_cap` dan `location_unconfirmed`.
- Rollback tanpa deploy: `XM_AI_REVIEW_SELECTION=legacy` di env API + worker, lalu restart keduanya.
- Tes: `api/test_review_selection.py`.
