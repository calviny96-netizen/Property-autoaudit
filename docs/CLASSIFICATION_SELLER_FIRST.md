# Seller-first classification guard

Problem: seller listings such as "JUAL RUMAH ... Cari rumah yang nyaman ...?" or "DIJUAL ... (Buyer only)" were
stored as `buyer_request` because marketing words (`cari`, `mencari`, `dicari`, `mau sewa`, `buyer only`,
`butuh cepat laku`) counted as request evidence in `parser._classification` and `parser._part_kind`.

## Behaviour (`api/parser.py`)
- When a text has request hits and a property category, and no strong request phrase (buyer/renter request or need,
  `cari beli/sewa`, `WTB`, `klien cari`, `japri spek`, `hot buyer/renter` ...):
  - a text that opens with JUAL / DIJUAL / DISEWAKAN / FOR SALE / FOR RENT / SEWA CEPAT is a `property_listing`;
  - a text with a seller marker in the first 150 chars, a price word and a spec word (lt/lb/luas/shm) and no
    `budget` is a `property_listing`.
- `_part_kind` (split parts that do not classify alone): a part with its own seller head is a listing, and the weak
  cue is `cari|budget` (no longer `butuh`).
- `buyer_brief`, buyer headings and every message without a seller head are untouched. Size parsing is untouched.

## Rollback
Set env `PARSER_SELLER_FIRST=0` (also `false`/`off`/`no`) on the api and worker containers and restart: the previous
behaviour returns. Default is on. Existing rows only change on reprocess/re-ingest.

## Not done (needs separate rollout)
Budget fallback fix (buyer requests stored as listing), recovery of seller-start messages without a category word,
extra `hot buyer` markers. See the diagnosis for numbers.

Tests: `api/test_parser_seller_first.py`.
