# GitHub Duplicate Repo Scanner

> Temukan repository GitHub publik yang merupakan **duplikat/salinan** — dinilai dari isi file
> (blob SHA), README, struktur, commit awal & fork — lengkap dengan filter keyword dan deteksi
> file `.env` yang ter-commit. Backend **FastAPI**, UI web tanpa build step.

Repo: <https://github.com/ads09/findyour_secrets>

**Topics:** `github` · `github-api` · `duplicate-detection` · `plagiarism-detection` ·
`code-similarity` · `fastapi` · `python` · `repository-analysis` · `secret-scanning` ·
`dotenv` · `security-tools` · `web-ui`

Mencari repository publik di GitHub yang merupakan **duplikat / salinan**, dengan filter
**include keyword** (bisa banyak, mode ANY/ALL) dan **exclude keyword** (bisa banyak).
Backend FastAPI, UI web tanpa build step.

Ada dua mode:

| Mode | Kapan | Hasil |
|---|---|---|
| **Target** | Kolom *Repository asli* diisi | Daftar repo yang menyalin repo tersebut, diurutkan dari skor tertinggi |
| **Keyword** | Kolom *Repository asli* dikosongkan, include keyword diisi | **Grup duplikat**: repo hasil pencarian yang saling menyalin, dengan repo tertua ditandai "kemungkinan asli" |

## Menjalankan

```bash
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
# opsional tapi sangat disarankan (rate limit 60 → 5000 request/jam, code search aktif):
export GITHUB_TOKEN=ghp_xxx
.venv/bin/uvicorn app.main:app --reload --port 8000
```

Buka http://localhost:8000. Token juga bisa diisi di UI (bagian *Opsi lanjutan*).
Dokumentasi API otomatis: http://localhost:8000/docs

## Mengisi filter di UI

Kolom include keyword, exclude keyword dan exclude owner menerima banyak nilai sebagai *tag*:

- ketik lalu tekan **Enter** atau **koma** untuk menambah satu tag;
- **paste** daftar yang dipisah koma atau baris baru, otomatis dipecah jadi beberapa tag;
- **Backspace** di kolom kosong atau klik **×** untuk menghapus.

Satu tag dicocokkan sebagai **satu frasa utuh** (tidak membedakan huruf besar/kecil):
`machine learning` hanya cocok bila kedua kata muncul berurutan. Untuk mewajibkan beberapa kata
secara terpisah, buat tag terpisah dan pilih mode **ALL**.

Kolom *Query pencarian tambahan* (di Opsi lanjutan) **tidak** dipecah oleh koma, karena query
GitHub bisa mengandung koma (mis. `in:name,description`); gunakan Enter untuk menambah query.

| Filter | Arti |
|---|---|
| Include keyword + mode ANY | repo lolos bila memuat **salah satu** keyword |
| Include keyword + mode ALL | repo lolos bila memuat **semua** keyword |
| Exclude keyword | repo dibuang bila memuat **salah satu** keyword; exclude selalu menang atas include |
| Exclude owner | buang semua repo milik user/organisasi tersebut |
| Cocokkan keyword di | field yang diperiksa: nama, deskripsi, topics, README, pesan commit, path file, file env |
| Scan file env | pola nama file env yang dideteksi (mendukung wildcard `*`) |
| Bahasa, min. stars | filter metadata GitHub |
| Skor minimum | batas kemiripan agar dianggap duplikat |
| Sertakan fork | ikut cari & analisis repo fork |
| Maks. kandidat | batas jumlah repo yang dianalisis mendalam (hemat rate limit) |
| Tunggu otomatis saat rate limit habis | jeda sampai limit reset lalu lanjutkan scan (lihat *Rate limit*) |
| Maks. waktu tunggu | bila reset lebih lama dari ini, scan berhenti dengan error |

Semua repo yang tersaring ditampilkan di bagian *Kandidat yang tersaring* beserta alasannya.

### Field pencocokan keyword

"Cocokkan keyword di" menentukan di mana include/exclude keyword dicari pada tiap repo:

| Field | Sumber | Biaya API |
|---|---|---|
| Nama, Deskripsi, Topics | metadata hasil search | gratis |
| README | isi README | sudah diambil untuk skor |
| Path file | daftar file (git tree) | sudah diambil untuk skor |
| Pesan commit | ±30 commit terbaru | +1 request / repo |
| File env | nama file env + isi file *contoh* | +request / repo saat ada keyword |

### Scan & deteksi file env

Mendeteksi file environment yang ter-commit di tiap repo. Pola diatur di *Scan file env*
(mendukung wildcard `*`), default `.env` dan `.env.*`; contoh pola lain: `.env*`, `.env.prod`,
`*.env`. Pencocokan memakai `fnmatch` pada nama file (abaikan huruf besar/kecil), termasuk file
di subfolder (mis. `backend/.env`).

Tiap file env diklasifikasikan:

- **secret** — file env asli (`.env`, `.env.dev`, `.env.prod`, `.env.local`, …). Repo yang
  meng-commit file seperti ini ditandai **⚠ .env ter-commit** sebagai peringatan kebocoran.
- **example** — placeholder (`.env.example`, `.env.sample`, `.env.template`, `.env.dist`).

**Keamanan — isi file env.** File `.env` asli di repo publik sering memuat kredensial sungguhan.
Alat ini **hanya mendata nama** file env asli (dari daftar file yang memang sudah diambil) dan
menandainya sebagai kebocoran; **isinya tidak pernah diambil, ditampilkan, atau diekspor.**
Hanya isi file *contoh* (placeholder) yang dibaca, dan hanya saat `env` dipilih sebagai field
pencocokan dan ada keyword. Dengan begitu alat ini berguna untuk mendeteksi kebocoran dan
duplikat, tanpa menjadi alat pemanen kredensial.

### Kombinasi include / exclude

Include dan exclude sama-sama opsional dan bisa dipakai sendiri-sendiri:

| Repo target | Include | Exclude | Perilaku |
|---|---|---|---|
| ada | – | – | semua kandidat diterima, hanya dinilai kemiripannya |
| ada | ✓ | – | hanya kandidat yang memuat include (ANY/ALL) |
| ada | – | ✓ | semua kandidat, kecuali yang memuat exclude |
| ada | ✓ | ✓ | memuat include **dan** tidak memuat exclude |
| kosong | ✓ | – / ✓ | mode keyword; exclude juga dipakai sebagai `NOT` di query |
| kosong | – | ✓ | **ditolak** (kecuali ada query tambahan) |

Exclude saja tanpa repo target tidak bisa dijalankan karena GitHub search butuh kata pencarian:
"semua repo kecuali X" bukan query yang valid, dan hasilnya tidak akan saling duplikat.
Isi repo target, tambahkan include keyword, atau tulis query tambahan (mis. `topic:ecommerce`).
UI menampilkan peringatan ini sebelum scan dijalankan.

## Cara kerja

### Mode target

1. **Profil target**: metadata, README, daftar file (git tree) dan *root commit*.
2. **Kumpulkan kandidat**: daftar fork, GitHub repo search (nama, kata kunci deskripsi,
   nama + tiap include keyword, query tambahan), dan code search kalimat unik README (butuh token).
3. **Pre-filter murah** (tanpa API call tambahan): exclude owner, exclude keyword di metadata,
   bahasa, min stars. Kandidat lalu diurutkan dan dibatasi `max_candidates`.
4. **Analisis mendalam** tiap kandidat dibandingkan dengan target → skor 0–100% (lihat *Penilaian*).
5. **Filter keyword** final di field yang dipilih, termasuk README.

### Mode keyword

1. **Cari repo** dari include keyword: mode ANY → satu query per keyword, mode ALL → satu query
   gabungan. Exclude keyword ikut dimasukkan ke query sebagai `NOT keyword`. Query tambahan juga dijalankan.
2. **Pre-filter** dan batasi `max_candidates` (urutan mengikuti relevansi GitHub search).
3. **Sidik jari** tiap repo: README, daftar file, root commit (+ pesan commit / isi file env
   contoh bila dipilih di *Cocokkan keyword di*). Filter keyword final diterapkan di sini.
4. **Bandingkan setiap pasangan repo**; pasangan dengan skor ≥ skor minimum dihubungkan,
   lalu dikelompokkan (union-find) menjadi grup duplikat.
5. Di tiap grup, repo yang **paling lama dibuat** ditandai *kemungkinan asli*, dan tiap repo
   menampilkan repo lain yang paling mirip dengannya. Repo tanpa duplikat tidak ditampilkan
   (jumlahnya disebut di peringatan).

Saran untuk mode keyword: gunakan token dan naikkan skor minimum ke ±50%, karena dengan
30% repo yang hanya mirip nama atau template bisa ikut tergabung. Grup juga bisa bersambung:
bila A mirip B dan B mirip C, ketiganya satu grup walau A dan C tidak terlalu mirip.

### Penilaian

| Sinyal | Bobot | Dasar |
|---|---|---|
| **Isi file** (Jaccard **blob SHA**) | 35% | file dengan byte identik punya SHA git yang sama, apa pun nama/lokasinya |
| README (Jaccard 5-gram kata) | 25% | isi README |
| Struktur file (Jaccard path) | 15% | daftar path file |
| Nama (SequenceMatcher) | 10% | nama repo |
| Deskripsi | 15% | deskripsi repo |

Sinyal "isi file" paling kuat: GitHub tree API mengembalikan blob SHA tiap file, sehingga
salinan terdeteksi walau semua file di-rename/dipindah. Sinyal yang tidak tersedia (mis. tanpa
README, atau SHA tak ada) dikeluarkan lalu bobot dinormalisasi ulang.

Untuk menghindari false positive: file **kosong** dan **boilerplate** (lisensi standar,
`.gitignore`, dll) diabaikan dari sinyal isi — banyak repo tak berhubungan memakai file identik
tersebut. Dan bila **hanya** nama/deskripsi yang cocok (tanpa isi/README/struktur), skor dibatasi
maksimal 60%, karena nama sama saja bukan bukti kuat sebuah salinan.
**Commit awal sama** → skor min. 95% (disalin beserta history).
**Fork langsung** dari target (mode target) → skor min. 90%.

Tiap hasil juga menampilkan daftar **file dengan isi identik** (`shared_files`, tertaut ke
file di GitHub) dan tanda bila daftar file repo **terpotong** (`tree_truncated`).

Hasil kedua mode bisa diekspor ke CSV / JSON. Kolom skor kini termasuk `content_sim` dan jumlah
`shared_files`; CSV mode keyword berisi nomor grup, `likely_original` dan `best_match`. Repo yang
meng-commit file `.env` asli ditandai lewat kolom `reasons` (**⚠ .env ter-commit**); daftar nama
file env ada di JSON (`env_files`), dan isi file `.env` asli tidak pernah ikut diekspor.

## Rate limit

| Jenis | Tanpa token | Dengan token | Reset |
|---|---|---|---|
| core (repo, README, file, commit) | 60 / jam | 5000 / jam | per jam |
| search | 10 / menit | 30 / menit | per menit |
| code search | — | 10 / menit | per menit |

Dengan **Tunggu otomatis** (aktif secara default), saat limit habis scan **dijeda** sampai
waktu reset dari GitHub (header `x-ratelimit-reset`, atau `retry-after` untuk *secondary rate limit*),
lalu request diulang dan scan dilanjutkan. Hasil yang sudah terkumpul tidak hilang. Selama menunggu,
request lain ke jenis limit yang sama juga ikut menunggu agar tidak membuang kuota.

UI menampilkan hitung mundur sampai reset dan tombol **Batalkan scan**. Scan yang dibatalkan,
atau yang berhenti karena error, tetap menampilkan hasil yang sudah ditemukan; di mode keyword,
repo yang sudah dianalisis tetap dikelompokkan.

Bila tunggu otomatis dimatikan, scan langsung berhenti dengan pesan error yang menyebut jam reset.
Server harus tetap hidup selama menunggu, karena job disimpan di memori.

## API

- `POST /api/scan` — body JSON, lihat `ScanRequest` di `app/scanner.py`; balikan `{"id": ...}`.
  Keyword dikirim sebagai array, bukan string dipisah koma. `target` kosong/`null` = mode keyword
  (wajib ada minimal satu `include_keywords` atau `custom_queries`).
- `GET /api/scan/{id}` — status, progress, `mode`, `results` (mode target) atau `groups` (mode keyword),
  kandidat tersaring, query yang dijalankan.
- `POST /api/scan/{id}/cancel` — batalkan scan (termasuk yang sedang menunggu rate limit).
- `GET /api/scan/{id}/export?format=csv|json`
- `GET /api/scans` — riwayat scan di proses ini (id, mode, status, label, jumlah hasil/grup).
- `POST /api/compare` — body `{a, b, token?, env_patterns?}`; bandingkan dua repo langsung,
  balikan skor, sinyal (termasuk `content`), `shared_files`, dan `shared_commit`.

Saat menunggu rate limit, `GET /api/scan/{id}` berisi `waiting_until` (epoch detik),
`waiting_resource` (`core` / `search` / `code_search`) dan `now` (jam server). Selama fase
pencarian, `collected` menunjukkan jumlah kandidat yang sudah terkumpul.

Contoh mode keyword:

```bash
curl -X POST localhost:8000/api/scan -H 'Content-Type: application/json' -d '{
  "include_keywords": ["fastapi", "online shop"], "include_mode": "any",
  "exclude_keywords": ["tutorial", "course"], "exclude_owners": ["bigcorp"],
  "language": "Python", "min_score": 0.5, "max_candidates": 40
}'
```

## Struktur proyek

```
app/
  main.py            FastAPI: endpoint /api/scan, status, cancel, export, dan serve UI
  scanner.py         alur scan (mode target & keyword), ScanRequest, state Job
  github_client.py   client async GitHub REST + logika tunggu rate limit
  similarity.py      fungsi murni: skor kemiripan, filter keyword, deteksi file env
  static/            UI tanpa build step: index.html, app.js, style.css
tests/               pytest (GitHub API di-mock dengan respx)
requirements.txt     dependensi (runtime + dev)
pytest.ini           konfigurasi pytest (asyncio)
```

## Tes

```bash
.venv/bin/python -m pytest
```

60 tes, GitHub API di-mock (tidak memakai kuota API saat menjalankan tes).

## Batasan

- Job disimpan di memori: hilang saat server restart. Karena itu jalankan uvicorn **satu worker**
  (default); dengan `--workers >1` tiap worker punya memori sendiri dan status job jadi tak konsisten.
  Saat penuh (50 job), hanya job yang sudah selesai yang digusur — job yang masih berjalan tidak pernah dibuang.
- Daftar fork diperiksa sampai 400 teratas (per popularitas); repo dengan fork lebih banyak akan
  diberi peringatan. Daftar file sangat besar bisa terpotong (ditandai `tree_truncated`).
- GitHub Search hanya mengembalikan maksimal 1000 hasil per query; repo yang disalin dengan nama
  dan deskripsi berbeda hanya bisa tertangkap lewat code search README (butuh token) atau query tambahan.
- Tanpa token, rate limit 60 request/jam cepat habis: ±3 request per kandidat di mode target,
  ±4 request per repo di mode keyword. Tunggu otomatis membuat scan tetap selesai, tapi bisa
  memakan waktu berjam-jam untuk scan besar; token tetap jauh lebih praktis.
- Penanda *kemungkinan asli* hanya berdasarkan tanggal repo dibuat di GitHub, bukan bukti kepemilikan.
