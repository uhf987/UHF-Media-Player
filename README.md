# UHF Video Player

PyQt5 + libmpv tabanlı, hafif bir video oynatıcı. Filmin sesinden **yapay zekâ ile altyazı üretir** ve bunu **bağlamı dikkate alarak Türkçeye çevirir**. Her şey yerel çalışır: ses, altyazı ve çeviri internete gönderilmez.

> Altyazı özellikleri üç dosyadan oluşur: `video_studio_player.py` (oynatıcı ve arayüz), `live_subtitle.py` (Whisper, çeviri, model yönetimi) ve `subtitle_sync.py` (altyazı senkronlama). Canlı yayın açma ve kayıt `live_stream.py`, link indirme (yt-dlp) `link_download.py` (motor), `download_window.py` (pencere) ve `dl_tools.py` içindedir.

## Özellikler

- **🔗 Canlı yayın (m3u8)** — Üst çubukta 📂'nin yanındaki 🔗 düğmesi link penceresini açar. Linki yapıştır (panoda bir http linki varsa hazır gelir), **▶ Oynat**'a bas; yayın doğrudan oynatıcıda açılır. Link 403 hatası veriyorsa pencerenin **Gelişmiş** bölümüne `Referer` (yayının bulunduğu site adresi) ve `User-Agent` yazılır; aynı bilgi hem oynatmada hem kayıtta kullanılır. Son girilen link ve gelişmiş ayarlar hatırlanır. Yayın kesilirse (ör. sunucu bağlantıyı kapatırsa) oynatıcı kendiliğinden duraklamaz, yayına otomatik yeniden bağlanır (üst üste 5 başarısız denemeden sonra yayının bittiğini bildirir). Tampon boşalırsa durum çubuğunda "Tampon dolduruluyor…" yazar.
- **⬇ İndirme (YouTube / m3u8 / mp4 linki)** — Üst çubuktaki **İndir** düğmesi (ya da 🔗 penceresindeki **⬇ İndir…**) indirme penceresini açar. Pencere video izlemeyi engellemez, kapatılsa da indirme sürer. Video yt-dlp ile yerel bir dosyaya indirilir; dosya olduğu için ✂ kesme, 💾 dışa aktarma, 🎙 altyazı, 🌐 çeviri ve 🔄 senkron çalışır. Notlar:
  - **Kalite:** varsayılan **En iyi**. Link yapıştırılınca videoda gerçekten bulunan çözünürlükler büyükten küçüğe listelenir, en altta **Yalnızca ses (mp3)** vardır.
  - **Hız:** Normal (tek bağlantı) · Hızlı (8 parça) · Çok hızlı (16 parça + aria2c, varsayılan). aria2c yalnızca düz dosyalarda (mp4 vb.) kullanılır; m3u8/DASH parçalarını yt-dlp kendisi paralel indirir.
  - **⚡ AUTO:** açıkken kopyaladığın her link kendiliğinden kuyruğa girer (En iyi kalitede; "Yalnızca ses" seçiliyse mp3). Açtığın anda panoda duran link indirilmez. AUTO ile inenler kendiliğinden açılmaz. Program her açıldığında kapalıdır.
  - **Kuyruk:** indirmeler sırayla yapılır; iptal, yeniden dene, kaldır, klasörü aç, oynat.
  - Aynı adda dosya varsa yenisi `film (2).mp4` olarak kaydedilir; yarım kalan indirme aynı linkle kaldığı yerden devam eder. Liste linkinden yalnızca ilk video iner.
  - YouTube'un **elle yazılmış** İngilizce altyazısı varsa birlikte indirilir ve `film.ai.en.srt` adıyla kaydedilir; 🎙'u beklemeden doğrudan 🌐 çeviriye geçilir. Otomatik (makine) altyazıları kasıtlı olarak alınmaz (satırları tekrarlıdır); altyazı yoksa 🎙 Whisper ile üretilir.
  - Araçlar (`yt-dlp`, `deno`, `aria2c`, gerekirse `ffmpeg`) ilk kullanımda program klasöründeki `bin` klasörüne (yazılamıyorsa `%LOCALAPPDATA%\UHFDownloader\bin`) indirilir ve günde bir kendiliğinden güncellenir. Oynatıcının yanında `ffmpeg.exe` varsa o kullanılır. UHF Downloader kuruluysa aynı `bin` klasörünü paylaşırlar.
  - Firefox kuruluysa YouTube'un "bot değilim" doğrulaması için Firefox çerezleri kendiliğinden kullanılır (okunamazsa çerezsiz denenir).
  - İndirme sürerken **İndir** düğmesi ilerlemeyi (⬇ 42%) gösterir. Program kapatılırken de sorar. Canlı (bitmemiş) yayınlar indirilemez: onları ▶ Oynat ile açıp ● ile kaydet.
  - DRM korumalı içerik indirilemez. İndirdiğin içeriğin telif haklarına ve sitenin kullanım koşullarına uymak sana aittir.
- **● Kayıt** — Kırmızı ● düğmesi o anki canlı yayını ffmpeg ile `-c copy` (yeniden kodlama yok, kalite kaybı yok) diske kaydeder. Basınca başlar (düğme yanıp sönen **■ KAYIT** olur, yanında süre ve dosya boyutu görünür), tekrar basınca dosya düzgünce kapatılır. Kayıt sürerken yayın bu pencerede oynamaya devam eder. Bu sırada başka bir video açarsan (📂, sürükle-bırak ya da dosyaya çift tıklama) ya da 🔗 ile başka bir yayın açarsan, o **ayrı yeni bir pencerede** açılır; kayıt yapan pencere ve kayıt hiç etkilenmez. Kayıt sürerken program **kapatılamaz**: pencereyi kapatmaya çalışırsan uyarı çıkar, önce ■ KAYIT ile kaydı durdurman gerekir. **Sağ tık:** kayıt klasörünü seç/aç, biçimi seç (`.ts` varsayılan, `.mkv`, `.mp4`). Başarısız olursa nedeni ve (403/404 için) ne yapılacağı gösterilir.

**Zamanlı kayıt:** ● düğmesinin yanındaki saat kutusuna başlangıç saatini yaz (örn. `21:30` ya da `21:30:15`, Windows saatine göre) ve ● düğmesine bas; düğme ⏳ BEKLİYOR olur ve kayıt o saatte otomatik başlar. Tekrar basarsan zamanlı kayıt iptal edilir. Kutu boşsa ● kaydı hemen başlatır. Saat bugün için geçmişse hemen mi yoksa yarın mı başlasın diye sorar. Kutu hiçbir yere kaydedilmez, program her açıldığında boş gelir. Zamanlı kayıt beklerken de program kapatılamaz ve başka video/yayın ayrı pencerede açılır.
  - Kayıt, oynatıcıdan bağımsız bir ffmpeg işlemidir ve yayına ikinci bir bağlantı açar.
  - Canlı yayında dosya gerektiren özellikler (🎙, 🌐, 🔄, 💾, ✂) çalışmaz; bunlar yerel dosyalar içindir.
  - DRM korumalı (şifreli) yayınlar kaydedilemez.
- **🎙 Altyazı** — Filmin sesini Whisper ile metne çevirir ve videonun yanına `film.ai.<dil>.srt` olarak kaydeder. Dosya zaten varsa yeniden üretmez, doğrudan yükler. İlerleme gösterilir, ikinci basışta işlem iptal edilir.
- **🌐 Translate** — Üretilen altyazıyı TranslateGemma (Ollama) ile istediğin dile çevirir. Kaynak dil, Whisper'ın algıladığı dildir (kendiliğinden bulunur). Basınca hedef dil sorulur: üstte favori diller (varsayılan Türkçe ve İngilizce), altta listedeki tüm diller. Tüm altyazı baştan sona çevrilir, bitince `film.ai.<dil>.srt` olarak kaydedilir ve otomatik yüklenir. O dile çevrilmiş dosya zaten varsa yeniden çevrilmez, doğrudan yüklenir. İkinci basışta işlem iptal edilir.
- **🔄 Senkronla** — Sürükleyip bıraktığın (ya da düğmeye basınca seçtiğin) altyazı filmle uyumsuzsa onu filme göre hizalar. Filmin sesinden çıkarılan Whisper altyazısı *referans* alınır; senin altyazının **metni korunur**, yalnızca zamanları düzeltilir. Sabit kaymayı (1–2 sn ya da dakikalarca), kare hızı farkını (25↔23.976 vb.) ve filmdeki kesinti/ek sahne farklarını (parça parça kayma) çözer. Referans (`film.ai.<dil>.srt`) yoksa önce 🎙 ile üretilir, bitince senkron otomatik başlar. Sonuç `<altyazı>.synced.srt` olarak kaydedilir ve yüklenir; orijinal dosya değişmez. Referans ve altyazı farklı dillerde olabilir. Eşleşme zayıfsa uyarı verir. Çalışırken tekrar basmak iptal eder.
  - **Ek sahneler:** Filmde olup altyazında bulunmayan sahneler (yönetmen kurgusu, çevirmenin atladığı bölümler) kayma sıçramasından tespit edilir; referans (ör. İngilizce) satırları **italik** olarak o boşluğa eklenir. Yalnızca güvenilir iki eşleşme arasında zaman kayması ≥ 8 sn sıçradıysa eklenir; kullanıcının tek tek atladığı satırlar doldurulmaz. Kapatmak için `live_subtitle.json` içinde `"sync_fill_missing": false` yazın.
  - Yöntem: konuşma var/yok desenlerinin FFT ile çapraz ilintisi (kaba hizalama) → zaman örtüşmesi ve metin benzerliğiyle satır eşleştirme → sağlam doğrusal/parçalı uyum; eşleşmeyen boşluklar ise komşu eşleşmelerin arasında parça parça (lego gibi) yeniden aranır. Mantık `subtitle_sync.py` içindedir (Qt'ye bağlı değildir, yalnızca `numpy`).
  - İsteğe bağlı: `pip install sentence-transformers` kuruluysa ve altyazı referanstan farklı dildeyse çok dilli cümle gömmeleri eşleştirmeyi güçlendirir (ilk kullanımda ~470 MB model indirilir). Kurulu değilse sistem yalnızca zaman desenleriyle çalışır.
- **⚑ Altyazıyı forced yap** (menü: Araçlar > *Altyazıyı forced yap…*) — Dublajlı filmlerde yalnızca ana dil (ör. İngilizce) dublajlanıp başka dildeki konuşmalar (Almanca, Rusça…) dublajsız kalırsa, elindeki **normal (tam) altyazıdan** forced satırları ayıklar: dublajsız yabancı konuşmaların çevirileri ve ekrandaki yazıların çevirileri ("BERLİN", "KAHİRE, MISIR"). Sonuç `<altyazı>.forced.srt` olarak kaydedilir (`film.tr.srt` → `film.tr.forced.srt`; Plex/Jellyfin/Kodi bu adı "forced" olarak tanır) ve **Forced** adıyla yüklenir; orijinal dosya değişmez.
  - **Yöntem (iki aşama):** (1) Seçili ses izinde konuşma bölgeleri bulunur (en çok 8 sn'lik parçalar), her parçanın dili Whisper ile **tespit edilir** (yazıya dökülmez). Sesin baskın dili ana dil sayılır (dublajlı izde Türkçe). Süresinin en az %40'ı Türkçe konuşmayla örtüşen satırlar **atılır**; en az %25'i yabancı konuşmayla örtüşenler **tutulur**. (2) Geri kalanlar (konuşması tespit edilemeyenler: gürültülü/müzikli sahneler ve ekran yazıları) için **satırın kendi zaman aralığındaki sesin dili** ayrıca ölçülür; ana dil (Türkçe) belirgin biçimde baskınsa satır atılır, **emin olunamıyorsa tutulur**. Yani kural: *eksik forced, fazla forced'dan kötüdür.* Çıktı her zaman bu ikinci aşamadan önceki adaylardan küçük ya da eşittir.
  - Dil analizi videonun yanına `film.langmap.json` olarak kaydedilir (parça dilleri + incelenen satırların dilleri); aynı filmde başka altyazı ya da eşik denemesi çok daha hızlı biter. Farklı ses izi seçerseniz otomatik yeniden yapılır; elle yenilemek için dosyayı silin.
  - **Altyazı filmle senkron olmalıdır** (kaymışsa önce ⇄ Altyazı senk.). Whisper modeli olarak `small` yeterlidir (analiz sırasında film boyunca birkaç yüz–bin kez dil tespiti yapılır). Dil tespiti Python'daki `faster-whisper` ile yapılır; yalnızca Subtitle Edit'in bağımsız motoru kuruluysa bu özellik çalışmaz.
  - Ayarlar `live_subtitle.json` içinde: `"forced_main_lang": "tr"` (ana dil yanlış bulunursa), `"forced_drop_main": 0.5` (satırın sesinde Türkçe olasılığı bu değere ya da üstüne çıkarsa satır atılır; yükseltirsen daha çok satır kalır), `"forced_min_foreign": 0.25`, `"forced_min_support": 0.0` (>0 yapılırsa tek başına duran kısa yabancı parçalar elenir; kısa isimlerden yanlış alarm azalır ama gerçek tek satırlar da kaybolabilir). Mantık `live_subtitle.py` içindedir (`main_windows`, `classify_cues`, `unknown_keep`); `python test_forced.py` ile sınanır.
- **✂ Otomatik satır bölme (çeviri sonrası)** — Çeviri bittiğinde uzun satırlar kendiliğinden bölünür: 42 karakteri aşan metin, virgül/noktalama sonrası tercih edilerek dengeli şekilde 2 satıra ayrılır (`merhaba benim adım hulusi,` ⏎ `istanbulda yaşıyorum.`). 2 satıra da sığmayacak kadar uzunsa altyazı, süresi karakter oranına göre paylaştırılarak birkaç altyazıya bölünür. Diyalog çizgileri ve `<i>` etiketleri korunur. `live_subtitle.json` içinde `"auto_split": false` kapatır, `"max_line": 42` satır uzunluğunu değiştirir. Eski bir çeviriyi düzeltmek için `live_subtitle.reflow_srt(giris, cikis, "tr")` kullanılabilir (ya da `film.ai.tr.srt`'yi silip yeniden çevirin).
- **📦 Model Ayarları** — Whisper modellerini indirme / silme / seçme penceresi. Yarım kalan indirme kaldığı yerden devam eder. TranslateGemma 4B / 12B / 27B seçimi ve kurulu olup olmadığının görünümü de burada.
- Favori diller `%APPDATA%\UHF\live_subtitle.json` içindeki `favorite_langs` listesinden değiştirilebilir (ör. `["tr", "en", "de"]`).
- Çeviri bloklar halinde, öncesi ve sonrası satırları bağlam vererek yapılır. Tekrar döngüsü (aynı yeri sürekli üretme) algılanır ve kurtarılır; cümleler birleştirilip yeniden bölünebildiği için Türkçe söz dizimi İngilizce satır bölünmesine bağlı kalmaz.

### Oynatıcı ve düzenleme

- **Oynatma** — libmpv motoru. Taramalı (interlaced) kaynaklar otomatik algılanır ve oynatmada deinterlace uygulanır. Dosyayı 📂 ile aç, pencereye sürükle-bırak ya da dosya ilişkilendirmesiyle çift tıkla (hep tek pencere kalır, yeni video mevcut pencerede açılır). Sürüklediğin `.srt` altyazı olarak yüklenir.
- **Ses ve altyazı** — 🔊 ses izi, 💬 altyazı izi seçimi, ⚙ altyazı boyutu/konumu. **L / R** düğmeleri bir kanal bozuk/sessizse diğerini iki hoparlörden de verir (mono).
- **En-boy oranı** — **4:3** ve **16:9** düğmeleri görüntüyü o orana zorlar, tekrar basınca orijinale döner. 📌 pencereyi her zaman üstte tutar.
- **🔄 Döndürme** — 90° saat yönü, 90° saat yönü tersi, 180°. Önizleme mpv'de gerçek döndürmeyle yapılır, dışa aktarmada aynı sonuç ffmpeg'e verilir.
- **⛶ Kırpma** — Video üzerinde şeffaf bir kutu belirir; tutamaçlarla sürükleyip istediğin alanı seçersin. Kırpılacak boyut etikette görünür. Döndürme açıksa kırpma, döndürülmüş görüntü üzerinden seçilir.
- **✂ Kesme** — Zaman çizgisi kırmızıya döner. Makasa bir kez basınca işaret konur, ikinci basışta aradaki kısım yeşile boyanır; istediğin kadar parça seçilip tek videoda birleştirilir. **Sil** işareti ya da parçayı siler. Video üzerinde tekerlek 5 sn sarar. Film şeridi 1 karelik adımla açılır (Ctrl + tekerlek adımı değiştirir). **Sahne analizi** geçişleri bulup renkli küpler olarak gösterir (hassasiyet 0.10); küpe tıklayarak seçilir, aradaki çizgi sürüklenerek düzeltilir, tekerlek yakınlaştırır. **Kayıpsız** düğmesi parçaları görüntüyü yeniden kodlamadan aktarır (8 bit taramasız H.264 için kareye tam; diğerlerinde anahtar kareden). Çıktılar `-1`, `-2` diye numaralanır. **Altyazıyı göm** işaretliyse Dışa aktar seçili metin altyazısını görüntüye kalıcı olarak yazar.
- **💾 Dışa aktar** — Döndürme, kırpma ve kesme **tek bir ffmpeg çağrısında** uygulanır. Sonuç, orijinalin yanına `_cropped`, `_rotated`, `_kesildi` ekleriyle (ör. `film_cropped_rotated.mp4`) kaydedilir; orijinal değişmez. Video yeniden kodlanır ama kaynağın bitrate'i korunur, ses olduğu gibi kopyalanır, taramalı kaynakların tarama tipi korunur. Uygunsa donanım kodlayıcı (NVIDIA > Intel > AMD) kullanılır, 10-bit/HDR ya da taramalı kaynaklarda ya da donanım başarısız olursa CPU'ya (libx264) düşülür. İptal edilebilir. ffmpeg yoksa oynatıcı çalışır, yalnızca dışa aktarma devre dışı kalır.
- **📷 Ekran görüntüsü** — Sol üstteki **📷 fotoğraf makinesi simgeli** düğme (ya da `Ctrl+S`) mevcut kareyi (altyazılar dahil) Masaüstüne `ekran_goruntusu_<tarih>.png` olarak kaydeder.
- **🎵 Şarkı tanıma** — Zaman çizgisindeki konumdan ~10 saniyelik ses alıp Shazam (shazamio) ile tanır. Yanındaki ✓ işaretliyse dosyayı otomatik `Sanatçı - Şarkı` olarak yeniden adlandırır; işaretli değilse yalnızca sonucu gösterir. Tanınan "Sanatçı - Şarkı" adı otomatik panoya kopyalanır (doğrudan Google'a yapıştırılabilir). Tanınamazsa dosyaya dokunulmaz.
- **⇄ Karşılaştırma modu** — İki videoyu (ör. orijinal ve upscale) aynı karede karşılaştırır. **Tab** ile 1 ↔ 2 geçilir, **Ctrl + tekerlek** ikisine birlikte yakınlaştırır, sol tık sürükleme görüntüyü kaydırır.

### Kısayollar

| Tuş / hareket | İş |
|---|---|
| `Boşluk` | Oynat / duraklat |
| `←` / `→` | 3 sn geri / ileri |
| Fare tekerleği | Ses ±5 |
| Çift tık (video) | Tam ekran aç/kapat (`Esc` çıkar) |
| `Tab` | Karşılaştırma modunda 1 ↔ 2 |
| `Ctrl` + tekerlek | Karşılaştırma modunda yakınlaştır |

## Gereksinimler

| Bileşen | Ne için |
|---|---|
| Python 3.10+ | Kaynak koddan çalıştırma |
| `PyQt5`, `mpv` (python-mpv), `requests` | Arayüz, oynatma, Ollama/indirme |
| libmpv (Windows: `libmpv-2.dll`) | Oynatma |
| `ffmpeg` / `ffprobe` | Sesi çıkarma, dışa aktarma, ● canlı yayın kaydı |
| Sesten metne motoru (aşağıya bak) | 🎙 |
| [Ollama](https://ollama.com) + TranslateGemma | 🌐 |

```bash
pip install PyQt5 mpv requests numpy
```

### Sesten metne motoru (ikisinden biri yeter)

1. **faster-whisper** (Python içi, önerilen)
   ```bash
   pip install faster-whisper
   ```
2. **Subtitle Edit'in `faster-whisper-xxl.exe` programı.** Python'da faster-whisper yüklenemezse program, Subtitle Edit'in indirdiği Purfview Faster-Whisper-XXL'i otomatik bulup kullanır. Şu klasörlere bakar:
   `%APPDATA%\Subtitle Edit\SpeechToText\Purfview-Faster-Whisper-XXL\` ve eski sürümlerdeki `%APPDATA%\Subtitle Edit\Whisper\Purfview-Faster-Whisper-XXL\`.
   Subtitle Edit uygulamasını açman gerekmez; yalnızca motorun orada kurulu olması yeterli.

GPU için NVIDIA ve CUDA 12 DLL'leri (cuBLAS/cuDNN) gerekir. GPU yoksa ya da kullanılamazsa işlemciye otomatik düşülür (daha yavaştır).

### Çeviri (Ollama)

Ollama'yı kurup açık tutun, ardından modeli bir kez indirin:

```bash
ollama pull translategemma:4b      # varsayılan
ollama pull translategemma:12b     # daha kaliteli
ollama pull translategemma:27b     # en kaliteli, çok VRAM ister
```

Ollama kapalıysa program "Ollama'yı açın" uyarısı verir. Model kurulu değilse yalnızca yukarıdaki komutu gösterir, kendisi indirmez.

## Çalıştırma

```bash
python video_studio_player.py
```

1. Filmi açın.
2. **🎙 Altyazı**'ya basın. İlk kullanımda 📦'dan bir Whisper modeli indirmeniz istenir (`large-v3` yüksek doğruluk, `small` işlemci için dengeli).
3. Altyazı hazır olunca **🌐 Translate**'e basın, hedef dili seçin (ör. Türkçe). Kaynak dilin kendisi hedef olarak seçilemez.

### Dosya adlandırma

| Dosya | Anlamı |
|---|---|
| `film.ai.en.srt` | Whisper çıktısı (dil kodu algılanan dildir) |
| `film.ai.tr.srt`, `film.ai.de.srt`, … | TranslateGemma çıktısı (hedef dile göre) |
| `*.part` | Üretim sürerken geçici dosya, bitince yeniden adlandırılır |
| `canli_YYYYMMDD_HHMMSS.ts` | ● ile alınan canlı yayın kaydı (biçim sağ tıkla `.mkv`/`.mp4` yapılabilir) |

## Veri konumları (Windows)

| Ne | Nerede |
|---|---|
| Whisper modelleri | `%LOCALAPPDATA%\UHF\whisper\faster-whisper-<ad>` |
| Ayarlar (seçili modeller, eklenen klasörler) | `%APPDATA%\UHF\live_subtitle.json` |
| Canlı yayın ayarları (son link, Referer/User-Agent, kayıt klasörü ve biçimi) | Kayıt defteri: `HKEY_CURRENT_USER\Software\UHF\UHF` |
| Canlı yayın kayıtları (varsayılan) | `Videolar` klasörü (sağ tık ile değiştirilebilir) |

Programı başka bilgisayara taşımak bu dosyaları taşımaz; her kullanıcı kendi modellerini 📦'tan indirir. Modelleri paketlemek istemezseniz bu klasörler dağıtıma girmez.

## Bağımsız paket (Python'suz bilgisayarlar için)

`derle.bat` dosyasına çift tıklayın (**Nuitka** ile derler; PyInstaller için `derle.bat --pyinstaller`). Ses tanıma motoru, ffmpeg, libmpv ve Visual C++ dosyaları pakete konur; hedef bilgisayarda Python ya da Subtitle Edit gerekmez.

- **Yalnızca derleyen bilgisayarda:** 64 bit Python 3.12, internet ve proje klasöründe `libmpv-2.dll`. C derleyicisi yoksa Nuitka kendisi indirir. İlk derleme uzun sürer.
- İsterseniz bir Whisper modeli ve NVIDIA (CUDA) kütüphaneleri de pakete eklenir.
- Derleme sonunda paket `--selftest` ile sınanır; çıktı `dist\UHF\` ve `dist\UHF-tasinabilir.zip`.
- Hedef bilgisayara klasörün **tamamını** kopyalayın.
- Çeviri için hedef bilgisayarda ayrıca Ollama gerekir.

## Elle exe oluşturma (PyInstaller)

`video_studio_player.py`, `win98.py` (Windows 98 görünümü), `live_stream.py`, `link_download.py`, `download_window.py`, `dl_tools.py` ve `live_subtitle.py` aynı klasörde olmalıdır.

```bash
pyinstaller --onedir --windowed --noupx --name UHF --icon=icon.ico --add-data "icon.ico;." video_studio_player.py
```

Derlemeden sonra `libmpv-2.dll`, `ffmpeg.exe` ve `ffprobe.exe`'yi `dist\UHF\` içine kopyalayın. `--onedir` hızlı açılır (`_internal` klasörüyle birlikte dağıtın).

> Python ortamınızda `torch` gibi ağır paketler kuruluysa derleme uzar ve boyut büyür. Bunun için bu proje özelinde temiz bir sanal ortam kullanın ya da `--exclude-module torch --exclude-module torchvision --exclude-module tensorflow` ekleyin.

Sesten metne motorunu exe'nin içine gömmek isterseniz temiz bir ortamda `faster-whisper` kurup `--collect-data faster_whisper --collect-binaries ctranslate2` ekleyin. `--collect-data` olmadan ses etkinliği tespiti (`silero_vad_v6.onnx`) pakete girmez ve tanıma çöker.

### Antivirüs yanlış alarmı ve Nuitka ile derleme

PyInstaller ile üretilen imzasız exe'ler bazı antivirüs motorlarınca (Defender dahil) şüpheli bulunabilir. Bunun kodla ilgisi olmadığı denendi: 5 satırlık boş bir PyQt5 penceresi (`QApplication` + `QLabel`) PyInstaller ile derlendiğinde de aynı motorlarca işaretlendi. `--onedir --noupx`, güncel PyInstaller ve bootloader'ı kaynaktan derlemek sonucu değiştirmedi. Aynı test dosyası **Nuitka** ile derlendiğinde temiz çıktı.

```bash
pip install nuitka
python -m nuitka --standalone --enable-plugin=pyqt5 --windows-console-mode=disable --windows-icon-from-ico=icon.ico --include-data-files=icon.ico=icon.ico --output-filename=UHF --output-dir=out video_studio_player.py
```

Çıktı `out\video_studio_player.dist\` klasöründedir; `libmpv-2.dll`, `ffmpeg.exe` ve `ffprobe.exe`'yi oraya kopyalayın. İlk derlemede Nuitka Dependency Walker ve (gerekirse) bir C derleyicisi indirmek için izin ister, `Yes` denir. Notlar:

- Nuitka'nın PyQt5 desteği eksik sayılıyor (thread/geri çağrı uyarısı verir). Derlemeden sonra videoyu açma, 🔗 ile canlı yayın, ● kayıt, 📷 ve 💾 dışa aktarmayı bir kez deneyin.
- Hata görmek için geçici olarak `--windows-console-mode=disable` yerine `attach` kullanıp exe'yi cmd'den çalıştırın.
- `--onefile` kullanmayın: her açılışta geçici klasöre açıldığı için antivirüsleri yeniden tetikleyebilir. Klasörü olduğu gibi dağıtın (zip) ya da bir kurulum programı kullanın.
- Yine de bir motor işaretlerse VirusTotal bağlantısını ve SHA256'yı paylaşın; ilgili motora yanlış alarm bildirin. Kalıcı çözüm kod imzalamadır.

## Sorun giderme

| Belirti | Çözüm |
|---|---|
| "Ses tanıma bileşeni yüklenemedi" | `pip install faster-whisper` veya Subtitle Edit'ten Faster-Whisper-XXL motorunu indirin. Pencerede asıl hata metni de gösterilir. |
| "Whisper modeli bulunamadı" | 📦'ı açıp bir model indirin ve seçin. |
| "Ollama'yı açın" | Ollama uygulamasını başlatın, 📦'ta ↻ Yenile'ye basın. |
| "Model kurulu değil" | Uyarıda yazan `ollama pull ...` komutunu çalıştırın. |
| GPU kullanılamadı mesajı | İşlemciyle devam eder; GPU için CUDA DLL'lerini `exe` yanındaki `cuda` klasörüne koyun. |
| Çeviri satırları eksik/tekrarlı | Program otomatik olarak daha küçük parçalarla yeniden dener; olmazsa satır satır çevirir. |
| Canlı yayın açılıyor ama kayıt "403" ile başarısız | 🔗 penceresinde **Gelişmiş**'e Referer (yayının bulunduğu site) ve User-Agent yazın. |
| Kayıt "404" ile başarısız | Link süresi dolmuş olabilir, taze bir link alın. |
| İndirme "YouTube giriş istiyor" diyor | Firefox'ta YouTube'a giriş yapıp tekrar dene (program Firefox çerezini kullanır). |
| İndirme "yt-dlp kurulamadı" | İnternet/antivirüs: `bin` klasörünü kontrol et; UHF Downloader'daki `⟳ UPDATE` de aynı klasörü yeniler. |
| ● "ffmpeg bulunamadı" | `winget install ffmpeg` ya da `ffmpeg.exe`'yi program klasörüne koyun. |

## Bilinen sınırlar

- Hedef dil listesi yaygın diller içindir; TranslateGemma'nın bazı dillerdeki kalitesi diğerlerinden düşük olabilir.
- Whisper çıktısı ses kalitesine, konuşmaya ve modele göre hata içerebilir. Çeviri, Whisper metnini baz alır.
- whisper.cpp (`ggml`) modelleri bu programla **uyumlu değildir**; yalnızca CTranslate2 (faster-whisper) modelleri kullanılır.
- `faster-distil-whisper` gibi distil modeller çoğunlukla yalnızca İngilizce içindir.
- Çok büyük modeller (`large-v3`, TranslateGemma 27B) ciddi bellek/VRAM ister.
- Kayıt, yayına ikinci bir bağlantı açar; bağlantı sayısını sınırlayan sunucularda oynatma ya da kayıt reddedilebilir. Kayıt, ● düğmesine basıldığı andan başlar (geriye dönük kayıt yoktur).

## Ek: bağımsız altyazı çevirici

Oynatıcıdan bağımsız kullanılabilen araçlar da vardır:

- `srt_ceviri.py` — komut satırından tüm SRT'yi bağlamlı çevirir (bloklar, yeniden deneme, kaldığı yerden devam).
- `srt_ceviri_ui.py` — yerel web arayüzü: SRT yükleme, canlı çeviri takibi, düzenleme ve indirme.

```bash
python srt_ceviri.py film.srt --src en --dst tr --model translategemma:12b
```

## Lisans

Lisansı eklemeyi unutmayın (`LICENSE` dosyası). Üçüncü taraf bileşenlerin lisansları kendilerine aittir: libmpv, ffmpeg, faster-whisper / CTranslate2, Whisper modelleri, Purfview Faster-Whisper-XXL ve TranslateGemma.

## Sesi altyazıya göre hizalama

Alt satırdaki **♪ Ses senk.** düğmesi Videoya uyumlu bir altyazıyı ölçü alır, senkronu bozuk dublaj sesini parça parça yerine oturtur. Boşluklar videonun orijinal sesiyle doldurulur; çıktı `.senkron.ac3` dosyasıdır. Döküm için varsa Faster-Whisper-XXL kullanılır. Tek başına da çalışır: `python audio_sync.py`.
