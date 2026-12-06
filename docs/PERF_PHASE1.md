# Optimasi Fase 1: matching inkremental (rencana, 3 Des 2026)

Tujuan: waktu matching per upload turun dari puluhan menit (Konig) menjadi beberapa menit, tanpa mengubah hasil.
Semua langkah di belakang flag yang default-nya **mati**. Setiap langkah bisa di-deploy dan di-rollback sendiri.

## 1. Hasil pengukuran (laptop, data produksi 2 Des 2026)

Replika read-only dari `_recompute_matches` (`api/matcher.py`), Konig penuh: 7.314 buyer unik, 37.423 listing unik.

| Bagian | Konig | RayWhite |
|---|---|---|
| Memuat buyer + 472 ribu baris listing, dedupe | 183 s | 33 s |
| `prepare_document` + indeks | 28 s | 7 s |
| Query Qdrant | **1.331 s (60% loop)**, 8.483 call, rata-rata 157 ms | 57 s (53%) |
| Mengumpulkan kandidat | 322 s | 10 s |
| Saring awal (monitored, jual/sewa, teks duplikat) | 151 s | 7 s |
| `assess_pair` | 380 s, 3,48 juta call | 31 s, 305 ribu call |
| **Total** | **2.434 s (40,6 menit)** | **149 s** |

Di production, tahap "match" Konig 2.354–3.435 s dan tahap "finish" 51–58 s. Satu upload Konig membawa 15–46 grup
buyer baru (dari 7.300) dan 55–193 grup listing baru (dari 37.400), ditambah 161–655 grup listing lama yang
mendapat salinan baru.

## 2. Kenapa lambat, dan kenapa inkremental bisa tepat

- Setiap upload menghapus **semua** pasangan perusahaan, lalu setiap buyer unik dihitung ulang terhadap listing
  (`matcher.py:164-252`).
- Pasangan hanya disimpan kalau buyer **atau** listing-nya "monitored", yaitu milik sales di watchlist atau
  mengandung keyword perusahaan (`matcher.py:223`).
- Perusahaan di production sekarang memakai mode sales, atau mode company dengan keyword. Di mode ini kandidat
  buyer B adalah: semua listing dengan kategori yang sama kalau B monitored, atau hanya listing monitored dengan kategori
  yang sama kalau B tidak monitored (`matcher.py:194-197`).
- Jalur lain (lokasi, cluster terdekat, Qdrant) hanya menambah subset dari himpunan itu. Pengecualiannya buyer
  tanpa kategori, yang kandidatnya hanya dari hasil Qdrant. **Perusahaan baru memakai mode company tanpa keyword
  ("unfiltered default")**: di sana kandidat buyer tanpa lokasi yang cocok HANYA hasil Qdrant top-50, jadi sebuah
  pasangan bisa ada atau tidak ada tergantung hit itu.
- Qdrant hanya menentukan skor `semantic`: `cosine × 100` kalau listing masuk top-50 buyer, selain itu 50
  (`matcher.py:231`). Hanya 238 dari 82.518 pasangan Konig (0,3%) yang skornya berasal dari Qdrant.
- Kesimpulan: pasangan yang perlu dihitung ulang hanya pasangan yang melibatkan grup buyer atau grup listing yang
  berubah. Penilaian setiap pasangan (`assess_pair`) hanya bergantung pada dua dokumen itu, setting, tabel lokasi
  dan skor semantic.

### Definisi "hasil sama"

- Baris dibandingkan pada `buyer_request_id`, `property_listing_id`, `score`, semua skor komponen, `explanation`
  dan `status`. `id`, `created_at` dan `updated_at` tidak ikut, karena sekarang pun baru di setiap run.
- Qdrant mode biasa (HNSW) memberi hasil identik pada koleksi yang tidak berubah (dua run penuh: 0 selisih). Hasil
  baru bisa berubah setelah titik baru masuk ke koleksi. Ini sudah terjadi hari ini antar dua run penuh.
- Target: hasil inkremental = hasil hitung penuh pada state database dan Qdrant yang sama. Titik baru yang
  menggeser hit lama keluar dari top-50 buyer lama TIDAK lagi pengecualian: pasangan bersih yang skor Qdrant-nya
  berubah dihitung ulang satu per satu (R3 di bawah). Yang tersisa hanya ketidakpastian Qdrant itu sendiri (HNSW
  lawan cosine tepat), lihat bagian "Penyimpangan yang terdokumentasi".
- Satu ketidakpastian lama yang ikut dibawa: kalau satu listing muncul di 2 kategori hasil Qdrant, skor semantic
  yang dipakai adalah hit terakhir. Urutan kategorinya mengikuti urutan `set` Python. Replay memakai urutan yang
  tercatat, jadi tetap sama.

## 3. Langkah-langkah

| # | Langkah | Flag | Mengubah hasil? |
|---|---|---|---|
| 1 | Alat uji kesamaan: test + replay data asli dalam transaksi yang di-rollback | - | Tidak, hanya alat uji |
| 2 | Percepatan hitung penuh | `XM_MATCHING_FAST=1` | Tidak (dibuktikan dengan langkah 1) |
| 3 | Matching inkremental | `XM_INCREMENTAL_MATCHING=off\|shadow\|on` | Tidak (shadow mode membuktikannya di production) |
| 4 | Antrian worker per perusahaan | `XM_WORKER_LANES=1` (sekarang) / `2` | Tidak |
| 5 | Hitung penuh terjadwal malam hari (saat inkremental `on`) | ikut langkah 3 | Tidak |

### Langkah 1: alat uji kesamaan

- `api/matching_equivalence.py` (modul + CLI) menjalankan run penuh dan/atau inkremental di dalam satu transaksi
  lalu **ROLLBACK**, mengambil semua baris `xm.matches`, lalu membandingkannya: hanya-di-A, hanya-di-B, skor/status
  beda, dan beda yang hanya karena semantic. Tidak ada data yang tersimpan.
- Skenario data asli: dokumen yang dibuat setelah waktu T disembunyikan sementara (`active=false` di transaksi yang
  sama). Lalu urutannya: run penuh (baseline + catatan hit) → aktifkan lagi → run inkremental → run penuh →
  bandingkan. Qdrant tidak berubah selama replay, jadi hasilnya harus identik 100%.
- Test unit/integrasi memakai stub Qdrant deterministik (top-50 cosine yang tepat atas dokumen di database test).
  Skenarionya: buyer baru, listing baru, salinan dengan id lebih kecil (canonical berganti), salinan yang membuat
  grup jadi monitored, buyer tanpa kategori, jual/sewa campur, dokumen di luar window.

### Langkah 2: percepatan hitung penuh (hasil identik)

Hitung penuh tetap dipakai untuk Reprocess, perubahan setting, dan sebagai cadangan inkremental.

- **2a.** Query Qdrant dijalankan lebih dulu di thread pool (4 sekaligus) sambil CPU menilai pasangan. Koneksi
  HTTP dipakai ulang (keep-alive). Query dan urutannya sama, jadi hasilnya sama.
- **2b.** Listing dimuat per grup konten di SQL (`DISTINCT ON`, canonical = id terkecil). `monitored` dihitung atas
  semua salinan. Peta id → canonical memakai kolom kecil saja. Target: RAM puncak Konig dari ±4,2 GB menjadi
  <1 GB, dan waktu muat jauh turun.
- **2c.** Buyer yang tidak monitored hanya mengumpulkan kandidat listing monitored. Listing lain toh dibuang di
  `matcher.py:223`. Urutan dan nilai `candidate_rows` untuk pasangan yang lolos tetap sama.
- **2d.** Indeks payload `transaction_type` di Qdrant (filter jual/sewa sekarang membaca payload dari disk). Ini
  bisa sedikit mengubah hasil perkiraan HNSW, jadi diukur terpisah dan diaktifkan sendiri.

### Langkah 3: matching inkremental

Tabel baru (additive, dibuat oleh `schema.sql`; kode memeriksa tabelnya ada sebelum dipakai, karena
`ensure_schema` bisa terlewat saat tabel terkunci):

- `xm.matching_state(company_id PK, watermark_at, fingerprint, buyer_docs, listing_docs, last_full_at,
  last_incremental_at, mode)`.
- `xm.matching_hits(company_id, buyer_id, category, position, recorded_at, hits jsonb)`: urutan hit Qdrant per
  buyer canonical per kategori dari run terakhir (±8.500 baris untuk Konig). Hanya ditulis kalau flag tidak `off`.

Fingerprint (kalau berubah → hitung penuh) berisi hash dari:
- baris `match_settings`;
- `matching_mode`, `search_terms`, `analysis_from`;
- daftar nomor watchlist;
- tabel lokasi;
- glossary;
- awal analysis window (berubah tiap awal bulan);
- versi kode matching (hash `matcher.py`, `matching_rules.py`, `location_index.py`, `embedding.py`,
  `matching_scope.py`);
- flag `reprocess_pending`.

Alur satu upload (`source='import'`):
1. Ambil lock perusahaan yang sama seperti sekarang. Muat universe (versi langkah 2b), lalu hitung canonical dan
   monitored per grup.
2. Pakai hitung penuh kalau salah satu berlaku:
   - belum ada state;
   - fingerprint beda;
   - jumlah dokumen ≠ jumlah lama + dokumen baru (tanda ada perubahan di luar upload);
   - grup kotor > 20%;
   - tabel baru belum ada.
3. Grup kotor = grup yang punya dokumen dengan `created_at > watermark_at`. Ini mencakup grup baru, salinan baru,
   canonical berganti dan monitored berubah.
4. Hitung ulang:
   - **R1.** Buyer kotor × semua listing: kode per-buyer yang sama persis, termasuk query Qdrant. Hit barunya
     dicatat.
   - **R2.** Buyer bersih × listing kotor: kode per-buyer yang sama, tapi indeks listing hanya berisi listing kotor.
     Hasil Qdrant diganti hit yang tercatat (dipetakan ke canonical sekarang, urutan sama). Salinan baru dari grup
     kotor dihitung cosine-nya secara lokal dan disisipkan ke daftar top-50 yang tercatat.
   - **R3.** Titik baru yang masuk top-50 buyer bersih mendorong hit terakhir keluar. Hitung penuh lalu memberi
     pasangan yang terdorong itu skor tanpa hit (semantic 50 default, atau tidak ada pasangan sama sekali kalau
     Qdrant satu-satunya jalur kandidatnya). Maka setiap pasangan bersih yang skor Qdrant-nya beda antara hit
     tercatat dan hit yang sudah disesuaikan dihitung ulang sendirian (buyer × indeks berisi listing itu saja, hit
     yang disesuaikan, tanpa panggilan Qdrant), dan baris lamanya diganti hasilnya (baris, atau tidak ada).
     Satu `assess_pair` per pasangan, bukan per buyer.
   - **Sisanya.** Buyer bersih × listing bersih: baris lama dipertahankan.
5. Mode `on`: hapus baris lama milik grup kotor, insert baris baru. Mode `shadow`: hitung penuh tetap jadi hasil
   resmi seperti sekarang. Hasil inkremental dihitung di memori lalu dibandingkan, dan ringkasan selisihnya dicatat
   di `audit_events` (`incremental_shadow`) dan log.
6. Langkah penutup tetap sama dan tetap atas seluruh perusahaan: `refresh_workspace_cache`, `log_matches` (history
   "new match" tetap benar), `snapshot_stock`, dan audit dengan jumlah total pasangan. Watermark dan state ditulis
   di transaksi yang sama.

Reprocess, perubahan setting dan job maintenance tetap selalu hitung penuh.

### Langkah 4: antrian worker per perusahaan

- Klaim job memakai lease per perusahaan (session advisory lock, seed baru). Job milik perusahaan yang sedang
  diproses dilewati. Urutan FIFO per perusahaan dan maintenance-sebelum-import tetap.
- Saat start, worker hanya mengembalikan job `processing` ke antrian kalau lease perusahaannya bebas. Sekarang
  worker kedua akan mengambil alih job yang sedang jalan.
- `XM_WORKER_LANES=2` menjalankan 2 jalur (thread) di satu proses. Thread AI Review dan pembersihan file hanya
  jalan sekali.
- Default `1` = persis seperti sekarang. Tidak perlu perubahan PM2 di server.
- Job milik worker yang mati dikembalikan ke antrian saat worker start lagi, atau berkala lewat
  `XM_REQUEUE_SWEEP_SECONDS` (default 0 dengan 1 lane, 300 dengan beberapa lane).
- Lease dijaga heartbeat `SELECT 1` tiap `XM_LEASE_HEARTBEAT_SECONDS` (default 30). `idle_session_timeout` di
  Postgres production tidak boleh di bawah 30 detik.

### Langkah 5: hitung penuh terjadwal

Saat inkremental `on`, worker menjadwalkan satu hitung penuh (tanpa reindex) di jam sepi (01:00–05:00 WIB) kalau
sejak hitung penuh terakhir sudah ada run inkremental. Selisih kecil dari Qdrant ikut bersih setiap malam.

## 4. Perkiraan hasil

| Situasi | Sekarang | Setelah Fase 1 |
|---|---|---|
| Upload Konig, tahap match | 39–57 menit (prod) | perkiraan 1–3 menit (R1 ±50 buyer dengan Qdrant, R2 ±7.300 buyer × ±700 listing kotor tanpa Qdrant), ditambah tahap finish ±1 menit |
| Upload RayWhite | ±2,5–3 menit | <1 menit |
| Reprocess / hitung penuh Konig | ±40 menit (laptop) | target <15 menit dengan langkah 2 |
| RayWhite menunggu di belakang Konig | rata-rata 47 menit, maksimal 5 jam | menit (langkah 3 + 4) |
| RAM puncak hitung penuh Konig | ±4,2 GB | <1 GB |

## 5. Rollout ke production

1. Deploy kode dengan semua flag mati, yang berarti perilaku sama persis. Tabel baru dibuat otomatis dan kosong.
2. Nyalakan `XM_MATCHING_FAST=1` setelah alat uji membuktikan hasilnya identik di data lokal.
3. Nyalakan `XM_INCREMENTAL_MATCHING=shadow` beberapa hari. Setiap upload tetap memakai hitung penuh, sambil mencatat
   selisih inkremental. Cek `audit_events` `incremental_shadow`.
4. Kalau selisihnya nol atau hanya selisih skor semantic kecil dari Qdrant aproksimasi, ganti ke `on`. Berhenti
   dan selidiki kalau `only_in_full` atau `only_in_incremental` tidak nol, atau ada `semantic_and_status` (status
   berubah): itu bukan noise Qdrant.
5. `XM_WORKER_LANES=2` kapan saja setelah langkah 1.

**Rollback:** matikan flag lalu restart worker. Tabel baru boleh dibiarkan, karena tidak dibaca saat flag mati.

## 6. Risiko dan penangkalnya

| Risiko | Penangkal |
|---|---|
| Inkremental melewatkan perubahan yang tidak lewat upload | Fingerprint + cek jumlah dokumen + Reprocess selalu penuh + hitung penuh malam |
| DDL tabel baru terlewat saat deploy (tabel terkunci) | Kode cek tabel ada; kalau belum, pakai hitung penuh |
| Selisih skor semantic dari Qdrant aproksimasi | Shadow mode mengukurnya di production; hitung penuh malam dan `full_too_old` (48 jam) membersihkannya |
| Dua lane saling ganggu CPU | Default 1 lane; lane kedua hanya mengambil perusahaan lain |
| History "new match" salah | `log_matches` tetap membaca seluruh `group_matches`, sama seperti sekarang |

## 7. Pembagian kerja

Opus mengatur dan me-review. Agent Sonnet (effort high) mengerjakan langkah 1, 2 dan 4 paralel di worktree
terpisah, lalu langkah 3 setelah langkah 2 masuk. Sesudahnya agent lain menjalankan replay data asli dan review
adversarial.

## 8. Ikut dalam deployment Fase 1 (keputusan 3 Des 2026)

Atas permintaan user, tiga pekerjaan AI Review dan parser dikirim bersama Fase 1. Masing-masing dikerjakan di sesi dan
branch sendiri dari `origin/main`, lalu digabung ke `perf/phase1` setelah tesnya lulus dan saya review. Belum ada yang
di-push.

| Pekerjaan | Branch | Isi | Perilaku saat deploy |
|---|---|---|---|
| Strict mode per sales | `feat/sales-strict-mode` | Edit preference (modal): strict location, strict size, custom prompt per sales. Prompt `review-v6`: buyer tanpa max dibatasi ukuran yang disebut + toleransi "above" (untuk **semua** sales). Lokasi ketat tetap memakai jarak dan radius company. External AI Review ikut membawa COMPANY KNOWLEDGE. Sales dengan Edit preference diproses di batch terpisah. | `review-v6` langsung berlaku (keputusan user), jadi AI Review lebih banyak reject untuk listing yang jauh lebih besar. Strict flag dan custom prompt default mati per sales. |
| Perbaikan parser | `fix/parser-size-strict` | "minim 2000- 2500" menyimpan max 2500; "tdk harus surabaya, bisa luar surabaya" tidak lagi dianggap strict. | Berlaku untuk upload baru. Dokumen lama baru berubah setelah reindex. |
| AI Review: Abaikan Memory Matching + Select All | (dari sesinya) | Checkbox default mati untuk export ulang; Select all / Unselect all di daftar sales. | Default tidak berubah. |

Urutan rollout tambahan, setelah langkah 1 di bagian 5:

1. Deploy semuanya sekaligus. AI Review run berikutnya memakai `review-v6`; jawaban lama tidak dipakai ulang
   karena versinya naik.
2. Set Edit preference untuk sales yang butuh aturan ketat (Konig 628165445606), lalu jalankan AI Review. Batch
   sales itu terpisah dari batch company.
3. Reindex Konig untuk menerapkan perbaikan parser ke dokumen lama. Lakukan setelah `XM_MATCHING_FAST=1` aktif,
   supaya hitung penuh yang ikut berjalan tidak makan 40-57 menit.

**Rollback:** strict flag dan custom prompt per sales cukup dikosongkan di Edit preference. Prompt `review-v6` dan
perbaikan parser di-rollback dengan revert commit-nya.

Keputusan user (3 Des): batas ukuran untuk buyer tanpa max hanya berlaku di AI Review. Engine Matching (Hot/Warm)
tidak diubah: "minimal X" tanpa max tetap terbuka ke atas. Setelah reindex, 43 request Konig seperti "Luas minimum
300m" (dulu salah dibaca tepat 300) jadi lebih longgar di halaman Matching, dan AI Review yang menyaringnya.

Konflik yang diperkirakan saat merge: `api/schema.sql` (tabel matching baru vs kolom baru di `tracked_sales`) dan
mungkin `api/workspace_cache.py`.

## 9. Hasil gelombang 1 (3 Des 2026)

Langkah 1, 2 dan 4 sudah dibuat, di-review adversarial, diperbaiki, dan digabung ke `perf/phase1`. Semua flag
default mati. Lease per perusahaan dan heartbeat-nya selalu aktif, karena requeue yang memeriksa lease hanya benar
kalau setiap klaim mengambil lease. Dengan 1 worker tidak ada perbedaan yang terlihat.

Hitung penuh, legacy vs `XM_MATCHING_FAST=1`, di laptop (data produksi, transaksi di-rollback):

| Perusahaan | Legacy | Fast | Selisih baris | RAM puncak fast |
|---|---|---|---|---|
| RayWhite (4.588 pasangan) | 110,7 dtk | 62,2 dtk | 0 | 242 MB |
| Demo (2.405 pasangan) | 199,4 dtk | 76,5 dtk | 0 | 532 MB |
| Konig (82.884 pasangan) | 2.434 dtk (replika) | 1.021 dtk | 0 vs replika | 900-943 MB (dulu ±4,2 GB) |

Mesin sedang dipakai agent lain, jadi waktunya berisik. Konig masih ±17 menit, belum di bawah target 15 menit: tahap
match terikat CPU di `assess_pair`, dan tahap penutup (`refresh_workspace_cache`, `log_matches`, ±128 dtk) belum
berubah. Tahap penutup ini juga akan menjadi batas bawah waktu run inkremental Konig (muat ±80-95 dtk + penutup
±128 dtk), kecuali tahap itu ikut dibuat inkremental nanti.

Indeks payload `transaction_type` (langkah 2d, `XM_QDRANT_PURPOSE_INDEX=1`) belum pernah dijalankan ke Qdrant asli
dan belum diukur.

## 10. Rekomendasi untuk mesin matching (review cabang samping, 3 Des 2026)

Tidak diubah di cabang ini karena `api/matching_rules.py` dan `api/matcher.py` di luar cakupan. Perlu keputusan sebelum reindex Konig.

**Minimum tanpa maksimum terbuka ke atas di matcher.** `hot_band` memang dirancang begitu ("a minimum only: [a, ∞)"), jadi
`band((300, None), (h, h), 15, 15)` mengembalikan `inside / 100` untuk h = 300, 400, 3.000 dan 12.000. Sebelum perbaikan parser,
"Luas minimum 300m" terbaca persis 300/300 (karena kata "minimum" belum dikenal) dan listing 12.000 m2 ditolak. Setelah reindex,
sekitar 43 dokumen Konig (51 di semua perusahaan) pindah dari persis ke minimum saja, jadi listing yang jauh lebih besar dari
kebutuhan buyer bisa menjadi Hot. Aturan "tanpa maksimum, batasnya ukuran yang disebut + toleransi atas" sudah ada di prompt AI Review
`review-v6`, tetapi belum di matcher, jadi pasangan yang diekspor tanpa AI Review tetap lolos.

Saran, aditif dan diberi flag (mis. `XM_MATCHING_MIN_CAP=1`, default mati): di `band`, bila kebutuhan area hanya minimum (a terisi,
b kosong), pakai batas efektif `a × (1 + up/100)` dengan toleransi "atas" perusahaan atau sales, lalu tolak (skor 0, sisi `above`)
bila listing lebih besar. Tambahkan tes: kebutuhan (300, None) terhadap listing 12.000 m2 harus ditolak, terhadap 340 m2 tetap lolos.
Ini mengubah hasil matching semua buyer "min X", jadi ukur dulu dampaknya di data Konig sebelum flag dinyalakan.

Alternatif tanpa menyentuh matcher: biarkan batas hanya di AI Review dan beri tahu sales bahwa ekspor tanpa AI Review masih terbuka ke atas.
## 11. Hasil implementasi langkah 3 dan 5 (branch `perf/phase1-incr`)

Kode: `api/matching_incremental.py` (baru), pengait kecil di `api/matcher.py` dan `api/worker.py`, DDL di
`api/schema.sql` (antara penanda `-- matching-state:begin` dan `-- matching-state:end`), alat uji di
`api/matching_equivalence.py`, tes di `api/test_matching_incremental.py`.

### Flag

| Flag | Nilai | Default | Arti |
|---|---|---|---|
| `XM_INCREMENTAL_MATCHING` | `off`, `shadow`, `on` | `off` | Dibaca setiap panggilan. Nilai lain dianggap `off`. |
| `XM_INCREMENTAL_MAX_DIRTY` | 0..1 | `0.20` | Batas bagian buyer atau listing yang kotor (diambil yang terbesar). |
| `XM_INCREMENTAL_MAX_AGE_HOURS` | jam, `0` = tanpa batas | `48` | Umur maksimum hitung penuh terakhir; lebih tua → import berikutnya hitung penuh. |

`off` memakai badan fungsi lama persis (legacy, atau fast kalau `XM_MATCHING_FAST=1`), SQL dan baris yang sama, dan
tidak menulis apa pun ke tabel baru. `shadow` dan `on` membuat hitung penuh memakai jalur fast dan mencatat state
serta hit Qdrant per buyer canonical per kategori (urutan kategori run itu). Buyer yang panggilan Qdrant-nya gagal
dicatat `failed` dan dihitung live pada run berikutnya.

### Aturan fallback ke hitung penuh (alasan tercatat di audit `incremental_run`)

1. `source` bukan `import` (`source_not_import`), atau `limit_per_request` dipakai (`limit_per_request`). Hitung penuh
   dengan `limit_per_request` tidak mencatat state dan hit, dan menghapus state yang ada (barisnya terpotong, jadi
   bukan dasar untuk run inkremental).
2. Tabel state belum ada (`tables_missing`) atau belum ada baris state (`no_state`).
3. Fingerprint beda (`fingerprint:<bagian>`). Bagian: `format`, `settings` (tanpa `updated_at`), `matching_mode`
   (mode efektif dari scope), `scope`, `search_terms`, `analysis_from`, `watchlist`, `location`, `glossary`,
   `reprocess_pending`, `code` (hash file matcher dan turunannya, termasuk `qdrant.py`, `reindex.py`, `entities.py`,
   `stock.py`).
4. Digest keanggotaan dokumen (`created_at <= watermark`) beda dari yang tercatat (`membership_changed`). Digest
   memakai hash seluruh baris dokumen (minus `entity_id`, `qdrant_point_id`), karena `updated_at` tidak selalu naik.
   Approve satu dan reject satu dengan jumlah sama tertangkap.
5. Digest baris `group_matches` beda dari yang tercatat (`matches_changed`): ada run lain atau edit yang menulis
   ulang baris.
6. Hitung penuh terakhir lebih tua dari `XM_INCREMENTAL_MAX_AGE_HOURS` (default 48, 0 = tanpa batas)
   (`full_too_old`). Batas umur ini tidak bergantung pada langkah malam berjalan atau tidak.
7. Tidak ada hit tercatat (`no_hits`), atau grup kotor > 20% (`dirty_over_limit`). Buyer bersih yang di-tie oleh
   titik baru (dihitung live seperti buyer kotor) ikut dihitung sebagai buyer kotor untuk batas ini.
8. Error sebelum tulis pertama (`incremental_error: ...`): membaca hit tercatat, merencanakan, atau menghitung.
   Semuanya ada di dalam savepoint, jadi error (baris hit rusak, bug, error database) berarti hitung penuh,
   bukan import yang gagal.

Watermark adalah `max(created_at)` dokumen yang ikut universe run itu (aktif, dalam analysis window, listing hanya
`review_status='auto'`), bukan `now()` dan bukan seluruh dokumen perusahaan. Digest dan watermark
diambil SEBELUM universe dibaca (transaksi READ COMMITTED dan edit dokumen tidak mengambil lock perusahaan). Edit
yang commit selama run (misalnya approve review item) jadi membuat digest run berikutnya beda
(`membership_changed`, hitung penuh), bukan dianggap sudah ikut dihitung. Dokumen yang dibuat setelah watermark
tetap kotor di run berikutnya.

### Penyimpangan yang terdokumentasi

Penyimpangan lama (hit yang tergeser dari top-50 membuat baris bersih lama tertinggal, bahkan baris ekstra di mode
company tanpa keyword) sudah ditutup oleh R3 di atas; tes `DisplacementTests` memeriksa mode company tanpa keyword,
company dengan keyword, sales dan dua run inkremental berturut-turut: 0 selisih terhadap hitung penuh pada Qdrant tiruan
yang tepat.

Yang tidak bisa dihapus: titik baru disisipkan ke top-50 tercatat dengan cosine tepat, sedangkan Qdrant asli (HNSW)
bisa tidak mengembalikan titik yang secara tepat masuk, atau mengembalikan satu yang secara tepat tidak masuk.
Selisihnya sama jenisnya dengan selisih antar dua run penuh. Dua konsekuensi:

- Replay terhadap Qdrant asli hanya memberi batas atas noise ini (Qdrant replay sudah memegang dokumen yang
  disembunyikan, jadi hit tercatat berasal dari pencarian aproksimasi). Ketepatan dinilai dengan `--qdrant stub`.
- `shadow` di data production mengukur laju sebenarnya, dan hitung penuh malam (serta `full_too_old`) menghapusnya.

Seri di batas top-50: titik baru yang skornya dalam 1e-6 dari hit ke-50 (atau dari hit yang akan terdorong keluar)
tidak ditebak (Qdrant memecah seri sembarang dan skor lokal float64 beda dari float32 Qdrant). Buyer itu ikut R1 dan
dihitung dengan Qdrant live (`tie_buyers` di audit). Seri antara titik-titik dari grup listing yang sama
(misalnya repost teks identik dari listing lama) tidak dihitung seri: Qdrant memilih yang mana pun, `match_request`
membaca listing canonical dan skor yang sama. Tanpa pengecualian ini, di data lokal 25-30% buyer RayWhite dan Demo
jadi buyer seri dan hitung inkremental jatuh ke penuh (`dirty_over_limit`).

### Langkah 5: mekanisme hitung penuh malam

Lane 0 worker, saat tidak ada job, memanggil `nightly_tick()` paling cepat tiap 300 detik. Hanya aktif kalau
`XM_INCREMENTAL_MATCHING=on` dan jam sekarang 01:00-05:00 Asia/Jakarta. Perusahaan "jatuh tempo" kalau
`last_incremental_at > last_full_at`, `nightly_attempt_at` lebih lama dari awal malam ini, dan tidak ada job import
atau maintenance yang `queued` atau `processing`. Worker mengambil lease perusahaan (`try_lease`), menandai
`nightly_attempt_at` (jadi tidak dobel dan tidak diulang kalau gagal), lalu memanggil `recompute_matches` penuh
tanpa reindex (`source='recompute'`, yang selalu hitung penuh dan mencatat state baru). Error ditangkap dan lease
dilepas di `finally`.

## 12. Status akhir (4 Des 2026, dini hari)

- `origin/main` (`c63f3c4`) sudah berisi gelombang 1 (fast path, worker lanes, harness), cabang samping (strict mode per sales, parser, Ignore Memory Matching) dan batch paralel AI Review, lewat push dari sesi strict mode atas permintaan user.
- `perf/phase1` = `origin/main` + gelombang 2 (incremental matching, bagian 11). Selisihnya 9 file, semua aditif; `XM_INCREMENTAL_MATCHING` default `off`, jadi tanpa flag perilakunya sama dengan main. Tabel `xm.matching_state` dan `xm.matching_hits` dibuat migrasi tapi tidak diisi selama flag `off`.
- Full suite di atas `perf/phase1` (DB tes baru tiap mode): flag off, `XM_MATCHING_FAST=1`, dan `XM_MATCHING_FAST=1 XM_INCREMENTAL_MATCHING=on` masing-masing 904 tes, 8 gagal yang sama: 6 lama (scope_lock ×2, scope_update_queue ×1, v4_features ×3) dan 2 yang tergantung jam (v50_platform, v50_progress), yang juga gagal di base.
- Rollout yang disarankan setelah deploy: `XM_MATCHING_FAST=1` dulu, lalu `XM_INCREMENTAL_MATCHING=shadow` beberapa hari sambil membaca audit `incremental_shadow`, baru `on`. Rollback kapan saja: hapus flag dan restart worker.

## 13. Fast path jadi default (6 Des 2026)

- `XM_MATCHING_FAST` sekarang **default menyala**: tanpa variabel itu di env, hitung penuh memakai `_recompute_matches_fast`. Server tidak perlu mengubah env; cukup deploy dan restart worker.
- Rollback tanpa deploy ulang: set `XM_MATCHING_FAST=0` di env API + worker, lalu restart worker. Kode lama (`_recompute_matches_legacy`) tidak diubah.
- Harness (`matching_equivalence.py`): run yang tidak menyebut `XM_MATCHING_FAST` tetap berarti engine lama (harness mengisi `XM_MATCHING_FAST=0`), jadi perbandingan `fast` vs `legacy` tetap berlaku.
- Verifikasi di laptop sebelum push, RayWhite setelah upload 5–6 Des (8.234 listing, 1.927 buyer): upload end-to-end lewat worker dengan fast selesai 242 dtk (match 167 dtk); harness fast vs legacy pada data yang sama: 5.483 baris `matches` dan `group_matches` identik, 0 selisih; fast 99,8 dtk / 265 MB, legacy 154,5 dtk / 397 MB.
- `XM_INCREMENTAL_MATCHING` tetap default `off`.
