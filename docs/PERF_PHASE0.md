# Optimasi Fase 0: index, query nomor HP, kunci startup, progress bar

Perubahan kecil yang tidak mengubah hasil aplikasi. Setiap bagian bisa di-deploy dan di-rollback sendiri.

## Isi perubahan

| # | Perubahan | File | Risiko |
|---|---|---|---|
| 1 | Index `raw_messages(company_id, sent_at)` | `api/schema.sql` | Sangat rendah: hanya menambah index |
| 2 | Query nomor HP hanya memakai `contact_phones` (tanpa `OR contact_phone`) supaya index GIN terpakai | `api/stock.py`, `api/matching_tracker.py`, `api/workspace.py`, `api/workspace_cache.py`, `api/matching_scope.py` | Rendah: hasil identik, lihat "Kenapa aman" |
| 3 | API dan worker menjalankan migrasi startup bergantian (advisory lock) | `api/db.py`, `api/app.py`, `api/worker.py` | Rendah |
| 4 | Progress bar tipis di atas layar saat data yang diminta user sedang dimuat | `lib/request-activity.ts`, `components/app/top-progress-bar.tsx`, `lib/workspace-context.tsx`, `app/page.tsx` | Sangat rendah: frontend saja |

### Kenapa menghapus `OR contact_phone` aman

Parser selalu menyimpan `contact_phone = contact_phones[0]` (`api/parser.py`, kedua jalur pembuatan dokumen).
Jadi setiap dokumen yang cocok lewat `contact_phone` pasti juga cocok lewat `contact_phones`. Di data produksi
2 Des 2026 tidak ada satu pun pengecualian (763.085 dokumen, semua tipe, aktif dan arsip). Cek ulang di
produksi sebelum deploy (langkah 1 di bawah).

## Urutan deploy ke produksi

Deploy kode terjadi saat tombol **Deploy now** di dashboard Platform Admin ditekan (menjalankan `deploy.sh`,
yang menarik `origin/main` dan me-restart API serta worker).

### Cara paling sederhana (tanpa tim server)

1. Merge branch `perf/phase0` ke `main`.
2. Buka halaman **Upload** tiap company: pastikan tidak ada upload yang sedang diproses. Hindari jam upload otomatis
   (sekitar 09:30, 13:00 dan 19:00 WIB).
3. Tekan **Deploy now**.

Saat start pertama setelah deploy, app membuat index baru sendiri (baris di `api/schema.sql`). Diuji di laptop
dengan data produksi: API siap setelah 18,7 detik, dibanding 2,4 detik untuk restart biasa. Jadi deploy ini
**sekali saja** ada jeda tambahan sekitar 15–20 detik (di server kemungkinan lebih cepat); selama itu halaman bisa
menampilkan error sebentar dan upload yang masuk menunggu. Deploy berikutnya kembali normal.

Kalau ada job yang sedang memegang tabel lebih dari 10 detik, app melewati pembuatan index (tercatat di log
sebagai "Schema check skipped"), tetap berjalan normal, dan membuat index pada restart berikutnya.

### Opsional: tanpa jeda tambahan (tim server membuat index lebih dulu)

Kalau jeda 15–20 detik itu tidak boleh terjadi, minta tim server menjalankan Bagian A **sebelum** merge.
Index lalu sudah ada, dan app hanya melewatinya saat start.

#### Bagian A — tim server, sebelum merge (copas di terminal server)

Sesuaikan baris `PSQL` kalau Postgres tidak dipasang langsung di server
(misalnya Docker: `PSQL="docker exec -i postgres-manusai psql -U postgres -d xm_property -v ON_ERROR_STOP=1"`).

```bash
PSQL="sudo -u postgres psql -d xm_property -v ON_ERROR_STOP=1"

# A1. Pastikan tidak ada upload atau reprocess yang sedang berjalan (hasil harus kosong / 0 rows)
$PSQL -c "SELECT 'import' AS job, status, count(*) FROM xm.imports WHERE status IN ('queued','processing') GROUP BY status
          UNION ALL SELECT 'maintenance', status, count(*) FROM xm.maintenance_jobs WHERE status IN ('queued','processing') GROUP BY status;"

# A2. Cek data: hasil harus 0 (kalau bukan 0, STOP dan kabari developer)
$PSQL -c "SELECT count(*) AS harus_nol FROM xm.documents
          WHERE contact_phone IS NOT NULL AND NOT coalesce(contact_phones @> ARRAY[contact_phone], false);"

# A3. Buat index tanpa mengunci tabel (beberapa detik sampai 1-3 menit)
$PSQL -c "CREATE INDEX CONCURRENTLY IF NOT EXISTS raw_messages_company_sent_idx ON xm.raw_messages(company_id, sent_at);"

# A4. Pastikan index valid: kolom indisvalid harus t
$PSQL -c "SELECT indexrelid::regclass AS index, indisvalid FROM pg_index
          WHERE indexrelid = 'xm.raw_messages_company_sent_idx'::regclass;"
```

Kalau A3 berhenti di tengah (koneksi putus/dibatalkan) atau A4 menunjukkan `f`, hapus lalu ulangi A3:

```bash
$PSQL -c "DROP INDEX CONCURRENTLY IF EXISTS xm.raw_messages_company_sent_idx;"
```

A3 menunggu transaksi yang sedang berjalan selesai dulu. Kalau terasa lama, biasanya ada upload atau reprocess
yang masih jalan (cek A1 lagi). Biarkan saja; jangan dibatalkan.

#### Bagian B — developer: merge dan deploy

1. Merge branch `perf/phase0` ke `main` (lewat pull request).
2. Di dashboard Platform Admin → **Deploy now**. Urutan restart API dan worker tidak lagi penting.

### Setelah deploy: cek log (tim server, opsional)

```bash
pm2 ls | grep -i property
pm2 logs --lines 200 --nostream 2>&1 | grep -iE "deadlock|traceback|startup failed" || echo "OK: tidak ada error startup"
```

Lalu di aplikasi: buka **Sales stock** dan **Matching tracker**. Angkanya harus sama seperti sebelum deploy, dan
saat pindah menu ada garis biru tipis di atas layar.

## Rollback

- Kode: revert merge commit Fase 0 di `main` lalu **Deploy now**. Versi `main` sebelum Fase 0 juga disimpan di branch
  `backup/main-before-perf-phase0` (commit `df95096`).
- Index boleh dibiarkan (tidak berbahaya, ikut terpakai oleh kode lama), atau dihapus dengan
  `DROP INDEX CONCURRENTLY IF EXISTS xm.raw_messages_company_sent_idx;`.
- Perubahan query nomor HP saja: kembalikan lima file query; tidak ada data yang perlu diubah.

## Hasil pengukuran lokal

Data produksi 2 Des 2026 yang dipulihkan di laptop (M1, Colima 4 CPU / 5 GB). Median dari 3 panggilan,
dibandingkan dengan baseline dalam kondisi cache hangat. Isi response **identik 20/20** sebelum dan sesudah.
Angka absolut laptop lebih lambat dari server; yang relevan adalah perubahan relatifnya.

| Endpoint | Konig sebelum → sesudah | RayWhite sebelum → sesudah |
|---|---|---|
| `/reprocess/status` (dipolling UI) | 2,02 → 0,03 dtk (**−99%**) | 1,86 → 0,02 dtk (**−99%**) |
| `/matching-tracker` | 11,59 → 6,30 dtk (**−46%**) | 0,59 → 0,49 dtk (−16%) |
| `/matching-tracker?direction=buyer` | 3,08 → 1,33 dtk (**−57%**) | 0,12 → 0,42 dtk (+0,3 dtk, lihat catatan) |
| `/matching-tracker/sales` | 3,23 → 2,26 dtk (−30%) | 0,21 → 0,18 dtk (−17%) |
| `/workspace` (daftar Match) | 2,56 → 1,51 dtk (**−41%**) | 0,22 → 0,14 dtk (−37%) |
| `/stock/listings` | 0,32 → 0,23 dtk (−28%) | tetap ~0,04 dtk |
| `/stock/overview` | 12,1 → 12,7 dtk (tidak berubah) | 1,06 → 0,37 dtk (−65%) |
| `/matches/recent/summary` | tidak disentuh di Fase 0 | tidak disentuh di Fase 0 |

Query "ada data lebih lama dari jendela analisis?": 1.837 ms (seq scan 2,1 GB) → 0,09 ms (index only scan).
Index baru: 21 MB, dibuat dalam 7 detik di laptop.

Catatan:
- **Buyer tracker RayWhite +0,3 dtk:** planner salah memperkirakan jumlah baris dan membangun bitmap buyer
  RayWhite sekali per nomor sales. Di database selisihnya ~70 ms saat cache hangat. Varian lain diuji (prefilter
  `&&`), tapi listing Konig menjadi 2× lebih lambat, jadi tidak dipakai.
- **`/stock/overview` Konig tetap ~12 dtk:** query-nya sekarang memakai index GIN, tapi 54 nomor × ~1.350 listing
  berarti 72.802 dokumen di 66 ribu halaman tabel harus dibaca, dua kali (`phone_counts` dan `extras`).
  Index tidak membantu volume sebesar itu. Kandidat berikutnya: gabungkan dua query itu, atau tabel ringkasan stok
  yang di-refresh worker setelah upload (Fase 2).
- Kunci startup diuji dengan dua proses bersamaan: proses kedua menunggu 2,0 dtk sampai yang pertama selesai.
- Progress bar diuji di workspace Konig: muncul saat Sales stock dimuat, hilang saat data tampil, dan tidak muncul
  selama 15 detik idle walaupun polling tetap berjalan. Console browser tanpa error.
