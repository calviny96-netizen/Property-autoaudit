# Seller-first classification guard

Problem: seller listings such as "JUAL RUMAH ... Cari rumah yang nyaman ...?" or "DIJUAL ... (Buyer only)" were
stored as `buyer_request` because marketing words (`cari`, `mencari`, `dicari`, `mau sewa`, `buyer only`,
`butuh cepat laku`) counted as request evidence in `parser._classification` and `parser._part_kind`.

## Behaviour (`api/parser.py`)
- When a text has request hits and a property category, no `budget` anywhere and no strong request phrase:
  - a text that opens with JUAL / DIJUAL / DISEWAKAN / FOR SALE / FOR RENT / SEWA CEPAT is a `property_listing`;
  - a text with a seller marker in the first 150 chars, a price word and a spec word (lt/lb/luas/shm) and no
    section heading is a `property_listing`.
- Strong request phrases (`_STRONG_REQUEST`, plus `_START_REQUEST`) always win: buyer/renter request or need,
  `cari beli/sewa`, `WTB`, `klien (saya) mencari/cari`, `hot request`, `(saya|kami) mencari rumah/...`,
  `dicari rumah/apartemen/tanah/ruko/gudang`, `japri spek`, `hot buyer/renter`, and a first line that opens with
  `dicari/dibutuhkan/mencari/cari/butuh` or `mau/ingin cari/beli/sewa` (not when that line is a question: a seller hook
  "Cari rumah nyaman ...?" stays copy). Bare `dicari` ("BANYAK DICARI", "Dicari penyewa serius") is not strong.
- `_part_kind` (split parts that do not classify alone): a part with its own seller head is a listing unless it has
  `budget` or a strong request phrase; the weak cue is unchanged (`cari|butuh|budget`).
- `buyer_brief`, buyer headings and every message without a seller head are untouched. Size parsing is untouched.

## Rollback
Set env `PARSER_SELLER_FIRST=0` (also `false`/`off`/`no`) on the api and worker containers and restart: the previous
behaviour returns. Default is on. Existing rows only change on reprocess/re-ingest.

## Deploy plan
1. Ship with the flag on (default).
2. Run `/reprocess` for ONE company first and diff its matches before/after (expect only buyer_request -> property_listing
   flips of seller texts; no text that starts with dicari/cari/butuh/mencari/dibutuhkan should flip).
3. If the diff is clean, reprocess wider, company by company. Rollback: `PARSER_SELLER_FIRST=0` and restart.

## Not done (needs separate rollout)
Budget fallback fix (buyer requests stored as listing), recovery of seller-start messages without a category word,
extra `hot buyer` markers. See the diagnosis for numbers.

Tests: `api/test_parser_seller_first.py`.
