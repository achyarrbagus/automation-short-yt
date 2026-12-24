# Otomatisasi berita animasi

Uji produksi tiga video dan satu unggahan private telah berhasil. Pemeriksaan teknis tidak menjamin kebenaran berita atau kualitas editorial.

Konfigurasi lokal: `.env` berisi `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, dan `ELEVENLABS_MODEL_ID`; nilai ini, kunci TikTok dan agent default juga bisa diisi dari **Pengaturan** di UI (lihat bagian Database app). Token OAuth YouTube disimpan per channel di `credentials/` (lihat bagian Multi-channel); script mengecek channel ID, bukan handle. Kedua lokasi dikecualikan dari Git dan Docker image. Pindahkan konfigurasi dan kredensial secara aman saat pindah komputer. Agent produksi dipilih dengan `--agent codex|claude|opencode` atau `AUTOMATION_AGENT` di `.env` (default `codex`). Codex memakai sesi dari `~/.codex/auth.json`, yang mungkin perlu login ulang pada perangkat baru. Claude memakai `CLAUDE_CODE_OAUTH_TOKEN` (buat dengan `claude setup-token` untuk langganan Pro/Max) atau `ANTHROPIC_API_KEY` di `.env`, atau gateway seperti profil `claude-gw` lewat `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` dan `ANTHROPIC_DEFAULT_*_MODEL` (salin dari `~/.config/open-gateway/claude-code.json`; perbarui `.env` jika token gateway berganti); login Keychain macOS tidak terbaca dari container. opencode memakai `~/.local/share/opencode/auth.json` dari host (login dengan `opencode auth login`) dan model opsional `OPENCODE_MODEL` (format `provider/model`).

Build image: `docker compose --profile automation build automation`. Uji produksi tanpa unggahan: `docker compose --profile automation run --rm automation`. Satu video pratinjau: `docker compose --profile automation run --rm automation --profile <nama> --single --batch <id> --agent claude`. `--profile` wajib jika ada lebih dari satu profile. Hasil dan log tersimpan di folder output profile (`outputs/<nama>/YYYY-MM-DD/`; @shorttku tetap di `outputs/YYYY-MM-DD/`). Setiap naskah dimulai dengan hook singkat dan audio mencampurkan backsound instrumental dari `assets/audio/` dengan narasi. Produksi memakai akses jaringan, kuota agent (Codex, Claude atau opencode) dan kredit ElevenLabs, dan mungkin memakan waktu lama. Hasil harus diperiksa sebelum digunakan.

Scheduler berjalan di dalam app (lihat di bawah) dan dinyalakan atau dimatikan dari kartu **Jadwal otomatis** di UI; statusnya tersimpan di `outputs/scheduler.json` (default mati) dan tetap berlaku setelah app restart. Saat dinyalakan, profile yang jam produksinya sudah lewat hari ini langsung dijalankan. Log ada di `outputs/scheduler.log`. Scheduler menjalankan setiap profile dengan `"auto": true` sekali sehari pada `hour`/`minute` profile itu (berurutan jika bersamaan) dan membaca ulang profile dari database tiap menit. Status terakhir per profile ada di `scheduler-state.json` dalam folder output profile. Untuk @shorttku: produksi 08.00 WIB, usulan unggah 12.00, 16.00 dan 19.00 WIB; waktu itu belum terbukti optimal. Jika gagal, scheduler mencatat kegagalan dan tidak mengulang hari yang sama secara otomatis. Penanda `upload-state.json` yang statusnya `upload_started` berarti hasil unggahan tidak pasti dan harus diperiksa di YouTube Studio sebelum percobaan lain; jangan hapus penanda tanpa pemeriksaan itu.

App (UI web + engine dalam satu container): `docker compose up -d app` lalu buka http://127.0.0.1:8765 (hanya dari komputer ini, tanpa login). Stop dengan `docker compose stop app`; log app dengan `docker compose logs -f app`. Container ini menjalankan produksi, upload, login OAuth (callback di port 8766 untuk Google dan 3455 untuk TikTok) dan scheduler; tidak perlu `.venv` di host. Setelah mengubah `requirements.txt` atau `Dockerfile`, jalankan `docker compose up -d --build app`. Pilih channel di dropdown kanan atas; semua isi halaman mengikuti profile itu. Dari sana bisa membuat 1 atau 3 video dengan agent pilihan, memantau tahap produksi, memutar hasil beserta validasi dan sumbernya, mengunggah private, terjadwal atau public sekarang (dengan konfirmasi; ditolak jika penanda upload sudah ada), serta menyalakan atau mematikan scheduler dan menjadikan channel otomatis atau manual. Log tiap proses tersimpan di folder batch (`ui-run.log`, `ui-upload.log`).

Skrip melakukan pengecekan teknis, bukan jaminan bahwa fakta, sumber, caption atau isi video sudah benar. Hasil agent dan akses layanan tetap perlu diuji.

## Multi-channel (profile)

Setiap channel YouTube punya satu profile (nama: huruf kecil, angka, tanda hubung) yang tersimpan di database app `credentials/studio.db`; token tetap di `credentials/`. Field profile (format JSON, contoh lengkap di `profiles/example.json.sample`):

- `topic`, `language`, `brief`: niche channel, dimasukkan ke prompt produksi (misalnya `"surprising, verified world history facts"`). Aturan sumber dan validasi tetap berlaku untuk semua niche.
- `category_id`, `language_code`: kategori dan bahasa video di YouTube (28 = Science & Technology, 27 = Education, 24 = Entertainment).
- `elevenlabs_voice_id`: suara khusus channel; kosong berarti voice default dari Pengaturan atau `.env`.
- `slots`: tiga jam tayang WIB; `auto`, `hour`, `minute`: ikut scheduler harian atau manual saja.
- `token_file`, `oauth_client_file`, `outputs_dir`: opsional. Default `credentials/youtube-token-<nama>.json`, `credentials/youtube-oauth.json` dan `outputs/<nama>/`. Profile `shorttku` memakai lokasi lama agar riwayatnya tetap.

Menambah channel dari UI: klik **+ Channel**, isi form, lalu **Simpan channel**. Ini hanya menyimpan profile; login dilakukan nanti dari kartu channel dengan **Login YouTube**. Tombol itu memunculkan **Buka halaman login**; buka di browser, pilih akun dan channel yang benar (batas 5 menit). Login butuh `credentials/youtube-oauth.json`. Niche, jadwal dan field lain diubah lewat tombol **Ubah** di kartu channel (nama tidak bisa diganti). Profile yang belum login bisa dihapus dari UI; yang sudah login sengaja tidak bisa dihapus dari UI agar token dan riwayatnya tidak hilang karena salah klik. Lewat terminal: buat file JSON dari `profiles/example.json.sample` dengan `channel_id` kosong, simpan dengan `docker compose exec app python scripts/profiles.py import <nama>.json` (nama file = nama profile; profile yang sudah ada ditimpa), lalu jalankan `docker compose exec app python scripts/youtube_auth.py --profile <nama>` dan buka URL yang dicetak. Channel ID dan token tersimpan otomatis. Jika `channel_id` sudah diisi, token hanya disimpan bila channelnya cocok. `docker compose exec app python scripts/profiles.py` menampilkan semua profile beserta status token; `... profiles.py export <nama>` mencetak isi satu profile sebagai JSON. Upload selalu memeriksa channel ID dan menolak manifest dari folder profile lain.

Kuota: YouTube Data API memberi 10.000 unit/hari per project Google Cloud dan satu upload memakan sekitar 1.600 unit, jadi semua channel yang memakai `youtube-oauth.json` yang sama berbagi sekitar 6 upload/hari. Untuk lebih dari itu, beri profile `oauth_client_file` dari project lain atau ajukan tambahan kuota. Batas upload harian channel YouTube sendiri (`uploadLimitExceeded`) berlaku terpisah per channel.

## TikTok (mode draft)

Setiap profile bisa ditautkan ke satu akun TikTok. Video yang lolos validasi dikirim sebagai **draft ke inbox TikTok**; tidak langsung tayang. Buka aplikasi TikTok, tempel caption, lalu publish. Mode ini tidak perlu audit TikTok. Direct post baru bisa setelah app lolos audit.

Setup sekali:

1. Buat app di [developers.tiktok.com](https://developers.tiktok.com/), tambahkan produk **Login Kit** (platform Desktop) dan **Content Posting API**, dengan scope `user.info.basic` dan `video.upload`.
2. Daftarkan redirect URI `http://127.0.0.1:3455/callback/`. Jika port diganti lewat `TIKTOK_REDIRECT_PORT`, URI harus ikut diganti.
3. Isi TikTok client key dan secret di **Pengaturan** pada UI (atau `TIKTOK_CLIENT_KEY` dan `TIKTOK_CLIENT_SECRET` di `.env`).
4. Di UI pilih profile, klik **Login TikTok**, lalu **Buka halaman login** dan login dengan akun TikTok niche tersebut (batas 5 menit). Lewat terminal: `docker compose exec app python scripts/tiktok.py auth --profile <nama>`.

Token tersimpan di `credentials/tiktok-token-<nama>.json` dan diperbarui otomatis (refresh token berlaku 180 hari; setelah itu login ulang). `open_id` akun disimpan di profile, dan upload ditolak jika akun yang login berbeda.

Kirim draft dari UI dengan **Kirim draft TikTok** di setiap video; caption siap salin ada di **Caption TikTok**. Lewat terminal: `docker compose exec app python scripts/tiktok.py upload --profile <nama> <manifest.json>`. Jika profile sudah login TikTok, `run_daily.py --upload` dan scheduler juga mengirim draft setelah upload YouTube. Status tersimpan di `tiktok-upload-state.json` di samping manifest; file ini mencegah draft ganda, jadi periksa dulu sebelum menghapusnya untuk mencoba ulang. Batas TikTok: 5 draft tertunda per 24 jam per akun.

## Database app

Profile channel dan pengaturan app tersimpan di SQLite `credentials/studio.db` (mode 600, di luar Git dan Docker image). Saat pertama dijalankan, app menyalin `profiles/*.json` lama ke database satu kali; setelah itu file JSON tidak dibaca lagi (dibiarkan sebagai arsip) dan profile yang dihapus di UI tidak muncul kembali.

**Pengaturan** (tombol kanan atas) menyimpan kunci TikTok, ElevenLabs (API key, voice ID, model ID) dan agent default. Nilai yang disimpan di sini menang atas `.env`; kolom yang dikosongkan memakai nilai `.env`. Kunci rahasia tidak pernah dikirim balik ke browser, hanya 4 karakter terakhir; biarkan kolomnya kosong untuk mempertahankan nilai lama, atau klik **Hapus** untuk kembali ke `.env`. `TIKTOK_REDIRECT_PORT`, token Claude/Anthropic dan variabel OAuth tetap hanya dari `.env`.

`studio.db` berisi rahasia: jangan dibagikan, dan salin bersama `credentials/` lainnya saat pindah komputer (sebaiknya saat app berhenti).
