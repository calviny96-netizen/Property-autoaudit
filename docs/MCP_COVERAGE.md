# Cakupan MCP Property AutoAudit

Inventaris ini memetakan aksi UI ke operasi FastAPI yang perlu tersedia bagi agent setelah login. Path di tabel relatif terhadap backend. Gunakan skema dari `app.openapi()` untuk kontrak tool. Snapshot [OpenAPI](openapi.json) dan [katalog lama](API_ENDPOINTS.md) belum memuat beberapa operasi yang dipakai UI, termasuk ringkasan import, daftar listing sales, Matching Tracker, prompt AI, dan riwayat pasangan AI.

## Layar dan aksi

| Layar atau tab | Aksi yang harus bisa dilakukan lewat MCP | Operasi yang dipakai UI |
| --- | --- | --- |
| Login dan My account | Login, baca akun sendiri, ganti password, selesaikan langkah password sementara, dan putuskan koneksi. Pendaftaran company dan pemilihan password menjadi bagian dari alur akun di browser sebelum koneksi MCP aktif. | `/auth/login`, `/auth/register`, `/auth/me`, `/auth/password`, `/auth/password/first`, `/auth/logout` |
| Home | Lihat statistik dan dashboard lintas pilihan periode, minta pembaruan, lihat ringkasan match terbaru, dan ambil PDF periode yang sama. | `GET /stats`, `/dashboard/report`, `/dashboard/overview`, `/matches/recent`, `/dashboard/export.pdf` |
| Match | Cari buyer/listing dengan ID, teks, status, tanggal buyer dan listing yang terpisah, filter sales, kelompok, dan paginasi. Baca tanggal yang tersedia, rekomendasi, dan review terkait. Simpan preferensi arah dan temperatur. Terapkan status per item atau massal dan pulihkan status. | `GET/PUT /preferences`, `GET /workspace`, `/workspace/dates`, `/workspace/groups`, `/entities/lookup`, `POST /workspace/recommendations`, `/ai/reviews/lookup`, `/entities/status` |
| Match → Export | Pilih seluruh hasil, grup tertentu, atau pasangan yang dipilih. Hasilkan PDF gabungan atau ZIP berisi PDF per kelompok. Dukung kedua arah, pilihan pengelompokan, pengambilan hasil, dan pembatalan export yang berjalan. | `POST /export/all/plan`, `/export/all/part`, `/export/all/cancel`, `/export/selection`, `GET /export/all/{token}/download` |
| Recent matches | Lihat ringkasan, tanggal, kartu, dan detail pasangan dengan filter dan paginasi. Tandai sudah dilihat, ubah status, dan export seluruh hasil, kartu terpilih (`recent_sources`), atau event terpilih (`recent_events`). | `GET /matches/recent`, `/matches/recent/days`, `/matches/recent/summary`, `POST /matches/recent/seen`, `/entities/status`, `/export/all/*` |
| Buyers | Cari buyer berdasarkan ID atau status, baca daftar dengan paginasi, dan nonaktifkan atau aktifkan kembali buyer. | `GET /buyers/list`, `POST /entities/status` |
| Matching Tracker | Lihat ringkasan, filter tanggal dan sales, daftar entitas dan riwayat, termasuk pilihan menyertakan arsip. | `GET /matching-tracker`, `/matching-tracker/sales`, `/matching-tracker/entities`, `/matching-tracker/history` |
| Sales stock | Lihat ringkasan dan listing per sales, filter dan lihat log, buat snapshot, unduh XLSX semua sales atau satu sales, dan kelola watchlist. | `GET /stock/overview`, `/stock/listings`, `/stock/log`, `/stock/export`, `POST /stock/snapshot`, `/stock/tracked*` |
| Upload | Estimasi durasi, unggah JSON WhatsApp dengan nama sales dan mode matching, lalu pantau ringkasan, detail, dan hasil import. | `GET /imports/estimate`, `/imports/summary`, `/imports`, `POST /imports` |
| AI Review | Lihat model, kredit, dan riwayat pasangan. Kelola prompt akun atau company sesuai izin. Estimasikan, mulai, pantau, dan batalkan review. Lihat pesan asli, ubah keputusan, lalu ambil hasil approved sebagai PDF atau ZIP. | `GET /ai/models`, `/ai/credits`, `/ai/pair-history`, `/ai/pair-history/{review_id}/messages`, `/ai/review-runs`, `/ai/review-runs/{run_id}`, `/ai/review-runs/{run_id}/results`, `/ai/review-runs/{run_id}/export`, `GET/POST /ai/prompts`, `PUT/DELETE /ai/prompts/{prompt_id}`, `POST /ai/review-runs`, `/ai/review-runs/estimate`, `/ai/review-runs/{run_id}/cancel`, `PUT /ai/reviews/{review_id}/override` |
| Settings → General | Baca profil dan izin efektif company. Ubah nama company, pengelompokan listing, dan default periode buyer/listing sesuai izin masing-masing. Profil saat ini menyediakan nama dan pengaturan terkait matching. | `GET/PUT /company/settings` |
| Settings → Matching | Atur toleransi, radius, area layanan, kata kunci company, penguncian kata kunci, kata kunci pribadi, mode Company/Sales, dan periode analisis. Minta reprocess, termasuk perluasan ke data lama, lalu baca progresnya. | `GET/PUT /settings`, `/company/settings`, `/search-default`, `PUT/DELETE /search-default/personal`, `POST /reprocess`, `GET /reprocess/status`, `/index/status` |
| Settings → Words & places | Lihat istilah dan saran lokasi, edit glossary secara massal, kelola cluster, alias dan hubungan jarak, preview dan terapkan import, unduh contoh serta CSV glossary dan lokasi. | `GET/PUT /glossary/entries`, `POST /glossary/entries/preview`, `GET /glossary/terms`, `/glossary/suggestions`, `/glossary/example.csv`, `/glossary/export.csv`, `/location-index/export.csv`, `/location-index`, `/location-index/areas`, `/location-index/neighbors`, `POST /location-index/preview`, `/location-index/import`, `/location-index/clusters`, `/location-index/aliases`, `/location-index/edges`, `DELETE /location-index/clusters/{cluster_id}`, `/location-index/aliases`, `/location-index/edges` |
| Settings → Sales watchlist | Tambah, edit, dan hapus nomor/label; ganti daftar dari teks atau import hasil parsing CSV/XLSX. | `GET /stock/overview`, `PUT /stock/tracked`, `POST /stock/tracked/parse`, `POST/PATCH/DELETE /stock/tracked/item` |
| Settings → Integration | Lihat metadata token per company, buat token dengan scope upload atau export, dan cabut token. Token baru ditampilkan sekali oleh backend. | `GET/POST /integration/keys`, `DELETE /integration/keys/{key_id}` |
| Settings → AI keys | Lihat status dan label key, tambah, jadikan default, dan hapus. Aksi ini khusus admin platform. | `GET/POST /ai/keys`, `POST /ai/keys/{key_id}/default`, `DELETE /ai/keys/{key_id}` |
| Team | Lihat daftar dan katalog akses fitur. Tambah pengguna, ubah akun, atur role dan akses fitur, lock/unlock, serta ganti password sementara sesuai izin. | `GET /team/features`, `GET/POST /team/users`, `PUT /team/users/{user_id}` |
| Admin → Companies | Lihat daftar company dan akun, buat atau ubah nama, approve/reject/aktifkan/nonaktifkan, masuk ke workspace, reset password, salin knowledge dalam mode merge atau replace, serta cek dan mulai deploy jika tersedia. | `GET/POST /admin/companies`, `PUT /admin/companies/{company_id}`, `POST /admin/companies/{company_id}/status`, `/admin/companies/{company_id}/reset-password`, `/admin/companies/{company_id}/copy-knowledge`, `GET/POST /admin/deploy`; lingkup workspace melalui `X-XM-Company-Id` dan, jika perlu, `X-XM-User-Id` |
| Admin → Usage & logs | Lihat penggunaan per periode, agregat bulanan, log dengan filter company/pengguna/aksi, dan aktivitas per company. | `GET /admin/usage`, `/admin/usage/monthly`, `/admin/logs`, `/admin/companies/{company_id}/activity` |
| Workflow export dan import | Rencanakan dan antrekan export, cek status dan manifest, batalkan, unduh per file atau gabungan PDF/ZIP, dan catat receipt setelah pengiriman. Unggah import dan cek job berdasarkan ID. | `/integration/exports*`, `/integration/imports*`; [kontrak workflow](WORKFLOW_INTEGRATION.md) |

## Preferensi yang dipakai bersama oleh UI dan MCP

| Aksi | Operasi |
| --- | --- |
| Baca keranjang Match, pilihan format, dan status petunjuk Custom. Ubah pilihan format atau status petunjuk. | `GET/PATCH /preferences/match` |
| Tambah pasangan, hapus pilihan, atau kosongkan keranjang Match. Batas keranjang mengikuti batas export pilihan sebanyak 200 pasangan. | `POST /preferences/match/basket/add`, `POST /preferences/match/basket/remove`, `DELETE /preferences/match/basket` |
| Baca daftar saran lokasi yang diabaikan, lalu abaikan atau pulihkan frasa. | `GET/PATCH /preferences/locations` |
| Baca kurs tampilan USD ke IDR. Admin platform bisa mengubah atau mengembalikan kurs akun sendiri ke default. | `GET/PATCH /preferences/ai-review` |

Keranjang, format, petunjuk, dan saran yang diabaikan mengikuti akun yang login dan company yang dipilih. Kurs mengikuti akun yang login, termasuk saat admin platform berpindah company. Export pilihan menerima pasangan dan format dari keranjang melalui `POST /export/selection`.

## Perilaku yang perlu diuji

- Login MCP menyediakan identitas pengguna. Uji pengguna dengan grant berbeda, admin company, dan admin platform. Ulangi setelah grant dicabut, akun dikunci, atau company dinonaktifkan. Uji dua company pada operasi baca, tulis, status job, dan unduhan.
- Jalankan data dan parameter yang sama dari UI dan MCP. Untuk pengaturan, verifikasi hasil baca dari kedua jalur setelah perubahan. Untuk export, verifikasi file, filter, kelompok, dan urutan langkah. Uji unggah JSON WhatsApp dan CSV/XLSX watchlist dengan file yang valid dan gagal validasi.
- Pertahankan konfirmasi UI untuk ubah entitas ke `deleted`, hapus cluster, hapus nomor watchlist, kosongkan keranjang Match, cabut token integrasi, hapus AI key, nonaktifkan/tolak company, perluas reprocess, dan mulai deploy. Uji setiap panggilan dengan serta tanpa konfirmasi.
- Verifikasi perubahan grant, role, dan password tim dengan akun yang sama di UI serta MCP. Periksa log perubahan, identitas pelaku, dan company tujuan. Nilai password atau token perlu dikecualikan dari log.

## Perbedaan yang perlu dilacak

- UI membatasi Upload ke admin platform. Middleware REST juga menerima izin `upload` dan role admin company. Recent export serta perencanaan grup AI Review memakai jalur export Match, sehingga `recent` atau `jev` saja belum cukup untuk semua kontrol di layar tersebut.
- Preview glossary dan watchlist menghasilkan baris yang bisa diperiksa sebelum diubah. Secara eksplisit kirim hasil akhir yang diinginkan pada tool simpan. Di UI, pilihan kolom watchlist dihitung dari hasil parsing sebelum daftar nomor tersimpan.
- Job integrasi memakai scope `property:export` atau `property:upload` pada jalur token workflow. Di MCP, job export workflow tersedia untuk admin company dan platform. Upload dan status job import mengikuti pembatasan layar Upload ke admin platform. Export dari layar Match mengikuti grant Match.

## Setup dan pemakaian

1. Atur `XM_MCP_PUBLIC_URL` ke URL HTTPS Property yang berakhiran `/api/mcp`.
   Untuk pengembangan lokal, gunakan origin loopback tempat frontend dan proxy berjalan.
2. Set `XM_COOKIE_SECURE=1` pada deployment HTTPS. Client yang mendukung OAuth DCR
   mendaftar melalui `/api/mcp/oauth/register`, yang diiklankan lewat `registration_endpoint`.
   Client memakai Authorization Code dengan PKCE S256 dan autentikasi client `none`.
   Callback harus berupa HTTPS atau HTTP loopback dan harus cocok persis saat login.
   Untuk client yang memerlukan registrasi manual, `XM_MCP_CLIENTS` bersifat opsional
   dan memetakan ID client ke daftar redirect URI.
3. Jalankan rilis API, worker, UI, dan konfigurasi proxy dari commit yang sama.
   API dan worker perlu berbagi direktori file MCP. Default-nya
   `/data/mcp-artifacts` pada volume `/data` yang sudah dipakai keduanya.
4. Tambahkan URL MCP ke client, pilih koneksi HTTP, lalu ikuti login dan konfirmasi
   di browser. Client dapat menemukan metadata OAuth dari respons `401`.
   Koneksi mengikuti masa berlaku sesi browser. Logout dari sesi tersebut
   memutus koneksi yang dibuat dari sesi itu. Tool `property_disconnect` memutus
   koneksi client saat ini.

Tool operasi normal menerima `path`, `query`, dan `body` sesuai skema yang
dipublikasikan di `tools/list`. Gunakan `company_id` untuk memilih company dan
`workspace_user_id` hanya jika operasi perlu konteks akun tertentu. Pilihan
company mengikuti aturan akses web. Gunakan `property_get_auth_me` untuk
melihat akun dan `property_get_company_settings` untuk membaca company aktif.
Contoh perubahan nama company melalui `property_put_company_settings`:

```json
{
  "company_id": "xm-co-00000000-0000-0000-0000-000000000001",
  "body": {"company_name": "Nama company baru"}
}
```

Aksi yang memerlukan konfirmasi memberi token satu kali yang berlaku lima menit.
Tampilkan tindakan itu kepada pengguna dan panggil lagi dengan parameter yang
sama serta `confirmation_token` setelah pengguna mengonfirmasi.

Untuk unggahan multipart, isi field file dengan `filename` dan `data_base64`.
Input JSON dibatasi 64 MiB secara default, termasuk encoding base64. Tool yang
menghasilkan file mengembalikan `file_id`, nama, dan URL download yang dapat
diakses dengan bearer token dari koneksi yang sama. Client yang hanya dapat
memanggil tool bisa membaca isi file bertahap melalui `property_read_file`
dengan `next_offset`. File MCP kedaluwarsa setelah satu jam.

Uji registrasi, login, penemuan tool, dan pengambilan file dengan client target
di staging. Pastikan kedua URL OAuth discovery di bawah `/.well-known/`
diteruskan ke backend API.

## AI Review eksternal

1. Panggil `property_post_ai_external_batches` dengan `{"body":{"limit":200}}`.
   Hasilnya memuat `batch_id`, ID stabil tiap pasangan, teks kandidat, dan skor engine.
   Tool `property_get_ai_external_batches_batch_id_download` memberi file JSON dari snapshot yang sama.
2. Setelah review, panggil `property_post_ai_external_batches_batch_id_results`.
   Isi `path.batch_id` dan `body.results` dengan satu keputusan untuk setiap `pair_id` di batch.
   Nilai `decision` adalah `recommend`, `reject`, atau `unsure`. Gunakan `confidence` antara 0 dan 1
   serta `reasons` berupa daftar alasan.
3. Gunakan `run_id` dari respons untuk melihat hasil melalui `property_get_ai_review_runs_run_id_results`.
   Hasil eksternal tetap terkait dengan snapshot skor engine. Pengiriman ulang JSON yang sama memakai run yang sama.

Swagger menampilkan kontrak yang sama di `/api/docs` setelah superadmin platform login.
