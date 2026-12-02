# Resmî Gazete Takip Sistemi

`resmigazete.gov.tr` adresini her gün deterministik olarak tarayan, `config.yaml` içindeki anahtar kelimelere göre filtreleyen ve sonuçları hem repoya (`reports/YYYY-MM-DD.md`) hem de isteğe bağlı olarak e-posta ile gönderen takip sistemi.

## Mimari İlkeler

- **Veri Toplama ve Analiz Ayrımı:** `scraper.py` yalnızca deterministik veri toplama, filtreleme ve dosya indirme yapar; hiçbir özet veya yorum üretmez.
- **Sıfır Halüsinasyon:** Yalnızca `resmigazete.gov.tr` üzerinden gerçekte çekilen başlıklar, metinler ve doğrulanmış bağlantılar kullanılır. Eşleşme yoksa çıktı açıkça `Bugün ilgili düzenleme bulunamadı` yazar.
- **Yerel Analiz Skill'i:** `.agents/skills/resmi-gazete/SKILL.md` yalnızca `reports/YYYY-MM-DD.md` ve indirilen `downloads/YYYY-MM-DD/` dosyalarını okuyarak hukuki/idari özet çıkarır; internette ek arama yapmaz.

## Dosya Yapısı

```text
.
├── config.yaml                          # Takip ve hariç tutma anahtar kelimeleri
├── scraper.py                           # Deterministik Resmî Gazete tarayıcısı
├── requirements.txt                     # Python bağımlılıkları
├── reports/
│   └── YYYY-MM-DD.md                    # Günlük tarama raporları
├── .github/
│   └── workflows/
│       └── daily_scan.yml               # Her gün TSİ 08:00 (UTC 05:00) GitHub Actions akışı
└── .agents/
    └── skills/
        └── resmi-gazete/
            └── SKILL.md                 # Antigravity yerel analiz skill'i
```

## Anahtar Kelimeleri Özelleştirme

`config.yaml` dosyasındaki `include_keywords` (takip edilecek kelimeler) ve `exclude_keywords` (hariç tutulacak kelimeler) listelerini düzenlemeniz yeterlidir. Eşleştirme Türkçe büyük/küçük harf (`İ/i`, `I/ı`) duyarsız çalışır.

## Yerel Çalıştırma

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python scraper.py
```

Belirli bir tarihi taramak için:
```bash
python scraper.py --date 2026-12-02
```

## GitHub Actions Kurulumu

1. Repo ayarlarında **Settings → Actions → General → Workflow permissions** bölümünden **Read and write permissions** seçeneğini etkinleştirin.
2. E-posta bildirimi için **Settings → Secrets and variables → Actions → New repository secret** altından aşağıdaki secret'ları ekleyin:
   - `SMTP_SERVER`: `smtp.gmail.com`
   - `SMTP_PORT`: `587`
   - `SMTP_USERNAME`: Gönderici Gmail adresiniz
   - `SMTP_PASSWORD`: Google Hesabınızdan oluşturduğunuz 16 karakterlik App Password (`https://myaccount.google.com/apppasswords`)
   - `MAIL_TO`: Raporun gönderileceği alıcı e-posta adresi
3. **Actions → Günlük Resmî Gazete Taraması → Run workflow** ile ilk manuel testi çalıştırabilirsiniz.
