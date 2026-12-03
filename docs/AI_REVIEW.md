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

## Strict mode, custom prompt per sales and the size cap (3 December 2026, prompt `review-v6`)

Some sales people need exact matches: a buyer who asks for Sidoarjo must never get a Kota Batu listing, and "LT 1000" must never get LT 12.000. Until now this needed a saved "Additional instructions" prompt picked by hand per run.

**Size cap for every pair (all sales, all companies).** Point 6 used to say a larger listing is fine unless the buyer set a maximum. Now, when the buyer states no maximum, the cap is the largest size the buyer named (a single number or a minimum) plus the "above" tolerance of the Tolerances line (`land_up_pct` for LT, `building_up_pct` for LB: the sales number's preference when set, else the company's Warm allowance, 15 % by default). With 15 %, "LT 1000" or "min LT 1000" allows at most 1.150 m2. Larger than the cap = reject, and the reasons give the cap. A stated maximum keeps its tolerance; the approximate-size and below-minimum rules are unchanged. The Tolerances line now reads "… up to 15 % above a stated maximum, or above the stated size when there is no maximum". **Expected effect:** pairs such as "min LT 200" against an LT 300 listing, recommended before, become reject. The matching engine (`api/matching_rules.py`) is unchanged, so it still finds those pairs; AI Review now rejects them. The version bump means no cached answers are reused.

**Strict mode and custom prompt per sales number.**
- **Where.** Settings → Sales watchlist → **Edit preference** (a modal that scrolls inside): section "Strict mode" with two switches, and "Custom AI Review prompt for this sales" (textarea, up to 4000 characters). Off / empty by default. The watchlist row summary shows "Strict location", "Strict size" and "Custom prompt" next to the tolerances.
  - *Strict location:* the listing must be in the city/regency the buyer named; another city or regency is always a reject (Sidoarjo ≠ Kota Batu / Malang / Pasuruan / Mojokerto). Inside it, COMPANY KNOWLEDGE decides: the named area or cluster fits; another cluster fits only when the location table calls it a nearby alternative within the company radius (km in the reasons, the usual "Need buyer approval" issue). Farther than the radius, or not established by the location table and not clearly inside the named area = reject. Areas the buyer allows ("bisa luar …", "atau dekat …", "tidak harus …") still fit.
  - *Strict size:* a single number is a target, so the "below" tolerance applies under it as well as the cap above it (with 15 %, "LT 1000" = 850–1150 m2); "min X" = X − below to X + above; a range a–b = a − below to b + above; outside = reject.
- **Which sales counts.** The same sales number whose tolerances apply (`tolerance_for`): the buyer's sales first, else the listing's sales. A number with only strict mode or a custom prompt also counts as "has a preference"; its tolerance numbers then follow the company setting.
- **On top of the company knowledge.** Every strict rule and custom prompt is added on top of the COMPANY KNOWLEDGE block (company settings and tolerances, places, distances, radius, glossary), never in place of it.
- **Prompt.** COMPANY KNOWLEDGE gets `Strict location: yes (preference of the buyer's sales): …` and/or `Strict size: yes (…): …`. The system prompt of that pair gets a "Sales strict mode" block after the standard rules, then the run's Additional instructions, then `Custom AI Review prompt for this sales:` with the sales number's text. Pairs whose sales has none of this get the standard `review-v6` prompt with no strict lines and no custom prompt.
- **Cache.** The switches and the custom prompt are part of `input_hash`; a change gives a fresh answer. Pairs without them keep the earlier key shape.
- **Audit.** `ai_reviews.hints.knowledge.tolerances` keeps `strict_location`, `strict_size` and `review_instructions` when they applied.
- **API.** `GET /stock/overview` adds `strict_location`, `strict_size` (false) and `review_instructions` (null) to each tracked number's `preferences`. `PUT /stock/tracked/preferences` accepts the same three fields (omitted = off / none; blank text is stored as null; over 4000 characters = 422).
- **One review per sales with a preference.** When a manual run starts, its pairs are split: the pairs with no sales preference stay in the first review ("Company setting"), and each sales number with an AI Review preference (any tolerance, a strict switch or a custom prompt; the buyer's sales first, else the listing's) gets its own review, "AI Review · Sales <name>", with its own rules. Each part is listed, opened, cancelled and exported on its own; the run page links the parts and shows the sales rules. **The parts of one start share one credit** (charged on the first part), so splitting costs nothing extra. The estimate lists the parts (`sales_batches`); `POST /ai/review-runs` and `GET /ai/review-runs/{id}` add `batches` (every part, first first) and the run payload adds `batch_group`, `batch_index`, `batch_count`, `batch_label` and `sales_batch` (phone, label, tolerances, switches, custom prompt, rules text). A company without sales preferences gets one review with none of these fields, exactly as before.
- **External batches (`external-v2`).** `POST /ai/external-batches` now sends, per candidate, `knowledge` (the structured company knowledge of the pair, without the sales phone) and `knowledge_text` (the rendered COMPANY KNOWLEDGE block), and per batch `prompt_version`, `system_prompt` (the standard prompt), `label` and `sales` (that sales number's tolerances, switches, custom prompt and a `rules` text to append after the standard prompt). Pairs of a sales number with a preference are saved as their own batch; the response is the first batch ("Company setting" when it has pairs) and `batches` lists every batch of the request (read the others with `GET /ai/external-batches/{id}`, import results per batch). Without sales preferences there is one batch and `batches` is null. All fields are additive; `external-v1` batches (no `prompt_version`) stay readable and importable and keep `external-v1` on their run. Schema: `prompt_version`, `batch_group`, `sales` on `xm.ai_external_batches`.
- **Rollback without a deploy.** Set `XM_AI_REVIEW_PROMPT=review-v5` on the API and worker and restart them: new runs use the `review-v5` system prompt (kept as `SYSTEM_PROMPT_V5`, hash pinned in a test), the old Tolerances wording, no strict lines or sales custom prompt, the `review-v5` cache key and no split per sales, so `review-v5` cached answers are reused again. Runs already queued keep what they were planned with. Unset it (default `review-v6`) to switch back. External batches stay `external-v2` (company knowledge per pair) and report the standard prompt in use.
- **Not covered.** Decision models (`jev-d2`) do not read COMPANY KNOWLEDGE, so neither the cap line nor strict mode reaches them. Not yet measured with the paid eval.
- **Deploy.** Additive: `strict_location` and `strict_size` (boolean NOT NULL DEFAULT false) and `review_instructions` (text, check ≤ 4000 named `tracked_sales_review_instructions_len`) on `xm.tracked_sales`, created by `api/schema.sql`. Deploy API, worker and UI together.

Regression coverage: `test_jev_review.py` (a start split per sales: labels, one credit, own rules in the prompt, same request_id; no split without preferences), `test_external_ai_review.py` (knowledge per pair, batch per sales, external-v1 still importable), `test_review_context.py` (`StrictModeTests`: size cap in the standard prompt and Tolerances line, precedence, knowledge lines, cache key, no strict lines or custom prompt for other pairs, prompt order, 4000-character prompt), `test_review_tracker_update.py` (save, read back, blank text, 4000/4001 characters, clear).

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
