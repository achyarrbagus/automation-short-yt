# Otomatisasi berita animasi

Uji produksi tiga video dan satu unggahan private telah berhasil. Pemeriksaan teknis tidak menjamin kebenaran berita atau kualitas editorial.

Konfigurasi lokal: `.env` berisi `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, dan `ELEVENLABS_MODEL_ID`. `credentials/youtube-token.json` berisi token OAuth channel @clipper_kecil. Kedua lokasi dikecualikan dari Git dan Docker image. Pindahkan konfigurasi dan kredensial secara aman saat pindah komputer. Container juga memakai sesi Codex dari `~/.codex/auth.json`, yang mungkin perlu login ulang pada perangkat baru.

Build image: `docker compose --profile automation build automation`. Uji produksi tanpa unggahan: `docker compose --profile automation run --rm automation`. Hasil dan log tersimpan di `outputs/YYYY-MM-DD/`. Setiap naskah dimulai dengan hook singkat dan audio mencampurkan backsound instrumental dari `assets/audio/` dengan narasi. Produksi memakai akses jaringan, kuota Codex dan kredit ElevenLabs, dan mungkin memakan waktu lama. Hasil harus diperiksa sebelum digunakan.

Scheduler telah diaktifkan sebagai profile `scheduler`; hari uji dilewati agar tidak mengulang batch. Hentikan dengan `docker compose --profile scheduler stop scheduler` dan jalankan kembali dengan `docker compose --profile scheduler up -d scheduler`. Jadwal sementara yang dikonfigurasi adalah 08.00 WIB untuk produksi, dengan usulan unggah 12.00, 16.00 dan 19.00 WIB; waktu itu belum terbukti optimal. Jika gagal, scheduler mencatat kegagalan dan tidak mengulang hari yang sama secara otomatis. Penanda `upload-state.json` yang statusnya `upload_started` berarti hasil unggahan tidak pasti dan harus diperiksa di YouTube Studio sebelum percobaan lain; jangan hapus penanda tanpa pemeriksaan itu.

Skrip melakukan pengecekan teknis, bukan jaminan bahwa fakta, sumber, caption atau isi video sudah benar. Hasil agent dan akses layanan tetap perlu diuji.
