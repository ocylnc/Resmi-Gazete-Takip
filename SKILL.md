---
name: resmi-gazete
description: >-
  Yerel ortamda "Bugünkü Resmi Gazete'yi analiz et" veya benzeri bir talep
  geldiğinde yalnızca scraper.py çıktısını (`reports/YYYY-MM-DD.md`) ve
  yerel olarak indirilen PDF/HTML/TXT belgelerini okuyarak sıfır halüsinasyon
  kuralıyla hukuki ve idari özet çıkarır. İnternette ek arama yapmaz.
---

# Resmî Gazete Yerel Analiz Skill'i

Bu skill, veri toplama katmanı (`scraper.py`) ile analiz/özetleme katmanını
kesin biçimde ayırır ve **sıfır halüsinasyon** ilkesiyle çalışır.

## Kesin Kurallar (İhlal Edilemez)

1. **İnternette ek arama YAPMA:** `search_web`, tarayıcı aracı veya harici URL
   çağrıları kullanma. Resmî Gazete dışındaki hiçbir kaynaktan bilgi ekleme.
2. **Yalnızca doğrulanmış yerel çıktıları oku:** Analiz için tek kaynak,
   `scraper.py` tarafından üretilen `reports/YYYY-MM-DD.md` raporu ve o raporda
   referans verilen `downloads/YYYY-MM-DD/` klasöründeki yerel dosyalardır
   (PDF, HTML ve çıkarılmış `.txt` dosyaları).
3. **Eşleşme yoksa yorum üretme:** Eğer `reports/YYYY-MM-DD.md` dosyası
   `Bugün ilgili düzenleme bulunamadı` sonucunu içeriyorsa, kullanıcıya aynen
   `"Bugün ilgili düzenleme bulunamadı."` bilgisini ve yalnızca rapordaki gazete
   sayı/tarih/taranan başlık sayısı özetini ver. Ek yorum yapma.
4. **Bağlantı ve alıntı sadakati:** Yalnızca raporda geçen doğrulanmış
   `resmigazete.gov.tr` linklerini birebir kullan. İndirilen belgelerde yer
   almayan madde numarası, tarih, kurum veya hüküm uydurma; metinde bulunmayan
   bir bilgi için açıkça `"İndirilen metinde yer almamaktadır."` ifadesini kullan.

## Adım Adım Çalışma Akışı

### 1. Bugünün Raporunu Kontrol Et veya Üret
- Bugünün tarihini (`YYYY-MM-DD`, `Europe/Istanbul`) belirle.
- `reports/YYYY-MM-DD.md` dosyasının mevcut olup olmadığını kontrol et.
- Dosya yoksa (veya kullanıcı güncel tarama istiyorsa) yerel ortamda `scraper.py`
  betiğini çalıştır:
  - Sanal ortam varsa: `.venv/bin/python scraper.py`
  - Aksi hâlde: `python3 scraper.py`
- Betik hata verirse kullanıcıya yalnızca gerçek hata mesajını bildir ve dur.

### 2. Raporu ve İndirilen Belgeleri Oku
- `reports/YYYY-MM-DD.md` dosyasını `read_file` ile oku.
- Raporda `"Bugün ilgili düzenleme bulunamadı"` yer alıyorsa Adım 4'e geçme;
  doğrudan sıfır eşleşme cevabını ver.
- Eşleşen her kayıt için raporda listelenen yerel dosyaları oku:
  - Önce `Çıkarılan Ham Metin` (`.txt`) dosyası varsa oku.
  - Belge PDF ise veya `.txt` eksik/yetersizse doğrudan `İndirilen Dosya`
    (`.pdf` / `.htm`) dosyasını `read_file` ile oku.

### 3. Hukuki ve İdari Özeti Üret
Her eşleşen düzenleme için yalnızca okunan metinlere dayanarak şu yapıyı kullan:

- **Gazete Bilgisi:** Rapordaki tarih, sayı ve tam sayı PDF linki.
- **Eşleşen Düzenlemeler:**
  1. **Başlık ve Doğrulanmış Link:** Rapordaki tam başlık ve `resmigazete.gov.tr` URL'si.
  2. **Bölüm / Tür / Eşleşen Anahtar Kelimeler:** Rapordan birebir.
  3. **Hukuki ve İdari Özet:** Düzenlemenin konusu, amacı ve kapsamı (yalnızca belge metninden).
  4. **Öne Çıkan Hükümler / Değişiklikler:** Madde referanslarıyla temel kurallar, hak/yükümlülükler veya teşkilat/usûl düzenlemeleri.
  5. **Yürürlük ve Yürütme Bilgisi:** Belgede belirtilen yürürlük tarihi ve yürütme makamı (yoksa belirtilmediğini yaz).

### 4. Son Doğrulama (Çıktıdan Önce)
- Verilen her URL `reports/YYYY-MM-DD.md` içinde birebir var mı?
- Özetlenen her hüküm doğrudan `downloads/YYYY-MM-DD/` altındaki dosyalardan mı geliyor?
- Harici internet bilgisi veya tahmin karışmış mı? (Karışmışsa sil.)
