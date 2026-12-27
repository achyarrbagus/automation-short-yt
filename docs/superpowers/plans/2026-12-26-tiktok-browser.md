# Rencana: TikTok melalui browser

## Tujuan produk

Menghubungkan satu akun TikTok ke setiap profil channel dan menyiapkan video yang sudah tervalidasi melalui situs TikTok, tanpa TikTok API dan tanpa AI agent. Automasi menggunakan Playwright untuk Python dan selector DOM. Pengguna login sendiri melalui browser; sesi tersimpan untuk penggunaan berikutnya.

**Keputusan yang masih diperlukan:** apakah tahap akhir berhenti sebelum tombol Publish atau aplikasi boleh mempublikasikan otomatis. Versi pertama dirancang berhenti sebelum Publish sampai pengguna memilih dan alur situs dikonfirmasi. Jangan menyebut video sebagai draft tersimpan atau terbit tanpa bukti dari TikTok.

## Lingkup dan pengalaman pengguna

- Dari kartu TikTok pada profil, pengguna memulai koneksi. Browser yang terlihat di komputer membuka halaman TikTok; pengguna menyelesaikan login dan verifikasi sendiri.
- Simpan profil browser terpisah untuk setiap channel dalam `credentials/`, yang sudah dikecualikan dari Git. Tampilkan identitas akun yang dapat dibaca dari halaman dan minta pengguna memverifikasinya sebelum menyimpan keterkaitan; jangan menebak jika identitas tidak terlihat.
- Dari video yang lolos validasi, pengguna memilih menyiapkan TikTok. Browser membuka halaman upload, memilih file video, mengisi caption dari judul dan deskripsi, lalu menunggu proses upload siap. Pengguna memeriksa dan menyelesaikan tindakan akhir di browser.
- Tampilkan status koneksi, proses, kesalahan, dan kebutuhan login ulang pada UI. Jika ada CAPTCHA atau verifikasi, hentikan automasi dan minta pengguna menyelesaikannya secara manual; jangan mencoba melewatinya.
- Tidak memakai client key, client secret, OAuth TikTok, model AI, atau API TikTok untuk alur baru. Otomasi terjadwal dan publikasi otomatis belum diaktifkan sampai keputusan produk dan uji nyata selesai.

## Arsitektur

Aplikasi web dan scheduler saat ini berjalan dalam Docker, sedangkan login memerlukan browser yang terlihat. Jalankan **worker lokal di host** sebagai proses terpisah dengan Playwright persistent context; browser dan profilnya berada di host. UI dalam container berkomunikasi melalui endpoint worker yang hanya bisa dijangkau secara lokal, dengan autentikasi token acak dan konfigurasi alamat eksplisit. Tentukan pemetaan alamat host Docker yang sesuai untuk macOS; jangan membuka worker ke jaringan publik. Pesan worker hanya menerima operasi yang ditentukan dan manifest milik profil, bukan perintah shell atau path sewenang-wenang. Pastikan path video di container diterjemahkan ke path workspace host yang terverifikasi.

Gunakan direktori sesi khusus per profil, bukan profil browser pribadi yang sedang terbuka. Batasi satu proses browser aktif per profil dengan lock; simpan izin direktori sesempit yang didukung OS. Sesi dapat kedaluwarsa dan harus diperlakukan sebagai kredensial. Jangan mencatat cookie, token sesi, atau isi storage browser. Tombol putuskan koneksi menghapus hanya sesi profil yang dipilih setelah konfirmasi.

Selector harus berbasis peran, label, dan atribut DOM yang stabil jika tersedia. Gunakan timeout dan pesan kesalahan yang jelas jika elemen berubah. Tidak ada bypass deteksi bot. Periksa ulang identitas akun sebelum upload; jika tidak dapat diverifikasi, hentikan dan minta pengguna memeriksa sesi.

## Tahapan implementasi

1. **Konfirmasi alur situs dan keputusan publikasi.** Periksa halaman login dan upload secara manual dengan akun pengguna setelah tersedia, termasuk cara membaca username, mengisi caption, mendeteksi upload siap, serta apakah situs mendukung draft yang benar-benar tersimpan. Dokumentasikan selector dan kondisi keberhasilan yang terlihat. Tentukan perilaku saat browser ditutup sebelum tindakan akhir.
2. **Worker dan sesi.** Tambahkan worker host Python/Playwright, instalasi Chromium, endpoint lokal terautentikasi, validasi input dan lock profil. Implementasikan mulai login, mendeteksi login, verifikasi identitas, status, dan putuskan koneksi. Simpan data sesi terpisah per profil di `credentials/`.
3. **Alur upload DOM.** Periksa kepemilikan manifest melalui mekanisme `profiles.owner` dan validasi `validate_video.validate` sebelum membuka file. Isi file dan caption, tunggu indikator siap, lalu berhenti untuk pemeriksaan pengguna. Simpan status per video secara atomik; gunakan lock dan cegah dua proses berjalan bersamaan. Jika hasil tindakan akhir tidak bisa diverifikasi, tampilkan status tidak pasti dan jangan mengulang otomatis.
4. **Integrasi UI.** Ubah kartu TikTok dan tombol video di `scripts/web_ui.py` agar menunjukkan status worker, akun, login ulang, dan penyiapan video. Berikan instruksi saat worker belum berjalan. Hapus ketergantungan pengaturan client key/secret dari alur browser; pastikan label tidak lagi menjanjikan draft inbox API. Jangan mengungkap data sesi melalui respons UI atau log.
5. **Migrasi dan scheduler.** Pertahankan data dan file token API lama selama migrasi; jangan menganggap `open_id` atau token lama sebagai sesi browser yang aktif. Nonaktifkan pengiriman TikTok otomatis saat scheduler berjalan sampai alur baru dan pilihan tindakan akhir disetujui. Perbarui `scripts/run_daily.py`, konfigurasi Compose dan dokumentasi agar perilakunya jelas; integrasi YouTube dan Instagram tetap berjalan.
6. **Verifikasi dan dokumentasi.** Buat pengujian terisolasi untuk pemilihan profil, validasi manifest, isolasi sesi, penguncian, penanganan timeout/login ulang, autentikasi worker, dan pencegahan pengulangan. Gunakan halaman fixture lokal untuk menguji selector dan urutan DOM tanpa akun nyata. Jalankan suite proyek. Uji manual pada akun TikTok pengguna hanya setelah login tersedia; catat hasil yang benar-benar diamati, termasuk apakah unggahan selesai dan apa yang terjadi setelah pengguna menutup browser. Perbarui README dengan instalasi, menjalankan worker, login, penggunaan, pemulihan sesi dan batasan.

## Kriteria penerimaan

- Pengguna dapat menghubungkan profil melalui login manual di browser dan memakai sesi yang sama lagi tanpa TikTok API.
- Akun profil lain tidak dipakai secara diam-diam; identitas yang tidak bisa diverifikasi menghentikan proses.
- Video yang bukan milik profil atau gagal validasi ditolak. File dan caption yang benar muncul di halaman upload.
- Browser berhenti sebelum publikasi sampai tindakan akhir diputuskan dan disetujui pengguna; status tidak mengklaim sukses tanpa bukti.
- CAPTCHA, sesi kedaluwarsa, perubahan DOM, worker mati, dan upload gagal menghasilkan petunjuk yang jelas tanpa pengulangan yang berisiko menggandakan unggahan.
- Tidak ada AI agent dalam alur TikTok. Cookie dan data sesi tidak muncul di log atau repository.
- Pengujian otomatis lolos; hasil uji terhadap TikTok sungguhan dilaporkan terpisah dari hasil fixture.
