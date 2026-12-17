# GBot hibrit bellek

“E17'de Moonshine'ı denedik. Bu karşılaştırmada yalnız Türkçe test setini kullan.”

| Bilgi | Yeri | Sonraki oturum |
|---|---|---|
| Yalnız Türkçe test seti | İstemcinin gönderdiği görev kısıtı | Yeni göreve taşınmaz |
| E17'de Moonshine denendi | Kaynak tur kimlikleri olan kalıcı kayıt | Aramayla bulunabilir |
| E17 → tests → Moonshine | Kayda bağlı, tipleri doğrulanmış ilişki | Geçerli bir dayanağı olduğu sürece kullanılabilir |
| Üretimde çalışan model | Bu cümle kanıt sağlamıyor | Ayrı bir dağıtım kaydı gerekir |

## Görev kapsamı

`POST /chat` ve `/ws/chat` aynı isteğe bağlı `task` alanını kabul eder.

```json
{
  "message": "İki koşunun hata oranlarını karşılaştır.",
  "task": {
    "goal": "ASR modeli seç",
    "constraints": ["Yalnız Türkçe test setini kullan"],
    "references": ["E17", "E18"]
  }
}
```

Sonraki istekte dönen `session_id` değerini gönder. `task` alanını atlamak görevi korur.
Yeni nesne önceki görevin tamamını değiştirir. `"task": {}` görevi temizler.
Oturum kapanınca görev silinir. Referanslar arama sorgusuna eklenir.

GBot görev metnini modele kullanıcı rolünde verir. Çıkarım için saklanan kullanıcı mesajı
özgün metindir. Model yanıtında kısıtı tekrarlayabilir. Bu alan gizli veri saklamak için uygun değildir.
Serbest konuşmadaki kısıtlar kendiliğinden yapılandırılmış göreve dönüşmez.

## Yazma ve okuma

1. [Runner](../gbot/agent/runner.py) bir turun mesajlarını ve bekleyen tur kimliğini birlikte kaydeder.
   Araç çağrıları tur sayısını değiştirmez. Oturum kapanınca son küçük grup da işlenir.
2. [Çıkarım](../gbot/memory/extraction.py) model ve embedding çağrılarını yazma kilidinin dışında yapar.
   [Şema](../workspace/memory_schema.md) ilişki adını ve tip çiftini belirler. `fact_index` aynı yanıttaki
   dayanağı gösterir. Eksik indeks yalnız tek kayıt varsa çıkarılabilir. Tanımsız ilişki atlanır,
   geçerli metin korunur. Şema revizyonu kayda yazılır. Güncelleme kararını AUDN verir.
3. [Yazma](../gbot/memory/writes.py) ekleme, değiştirme, geçersiz kılma veya olduğu gibi bırakma
   kararını uygular. [Depo](../gbot/memory/store.py) kararı ve kuyruk onayını aynı işlemde tamamlar.
   Hata durumunda tur bekler. Yeni tur veya API başlangıcı uygun grupları yeniden dener.
   Birden fazla işçi aynı grubu okursa yalnız biri değişiklikleri kaydedebilir. Model çağrısı tekrarlanabilir.
   Geçici notlar da kendi işlemleri tamamlandığında kaldırılır.
4. [Arama](../gbot/memory/retrieval.py) FTS5 ve vektör sonuçlarını sıra üzerinden birleştirir.
   Aynı kayıt bir kez yarışır. Tam kayıt kimliği önceliklidir. Vektör yoksa metin araması çalışabilir.
   Yazma sırasında benzer kayıt karşılaştırması hâlâ embedding gerektirir.
5. [Bağlam](../gbot/agent/context/builder.py) görünür kayıtları, dayanağı bulunan ilişkileri ve
   güncel wiki sayfalarını seçer. Son dayanağı arşivlenen ilişki kapanır. Eski sayfalar sabitlenmiş
   olsalar bile yeniden derlenene kadar dışarıda kalır. Araç dönüşünde kullanıcıya ait bellek
   revizyonu değiştiyse [ajan](../gbot/agent/nodes.py) bağlamı yeniden kurar.

## Kullanıcı denetimi

`gbot memory reflect "Moonshine" --user-id owner` en fazla 12 ilgili olaydan bir yöntem önerisi üretir.
Öneri için en az iki ayrı oturuma ait geçerli kaynak kimlikleri gerekir. Komut belleğe yazmaz.
Kaynakların öneriyi gerçekten destekleyip desteklemediğini kullanıcı değerlendirir.

Obsidian aktarımı tek yönlüdür. Önceki aktarımın özeti `.gbot-exports.json` içinde tutulur.
Elle değişen veya geçmişi bilinmeyen dosyalar çakışma olarak bildirilir. Yerel değişiklikleri
koruyarak kendin birleştir. GBrain bağlantısı ve otomatik kural üretimi bu sürümün kapsamı dışında.

## Mevcut kurulumu taşıma

1. Uygulamayı durdur. SQLite yedekleme API'siyle tutarlı bir kopya al. Özel çalışma alanını da yedekle.
2. Özel şeman varsa [örnek dosyanın](../workspace/memory_schema.md) YAML başlığını ve ilişki
   indekslerini kendi sözlüğüne uyarla. `memory.schema_path` varsayılan olarak `workspace/memory_schema.md`.
   Özel ajan yönergelerini de [örnekle](../workspace/agents/memory/AGENT.md) karşılaştır.
3. Önce kopyayı yeni sürümle aç. SQLite FTS5, JSON işlevleri ve sqlite-vec gerekir.
   Depo açılışta şemayı v30'a taşır, metin indeksini kurar ve mevcut kaynak bağlantılarını aktarır.
   Kaynaksız eski ilişkiler yönetim ekranında incelenebilir. Eski sohbetler toplu çıkarıma girmez.
4. `PRAGMA user_version` değeri 30, `PRAGMA integrity_check` sonucu `ok` olmalı.
   `PRAGMA foreign_key_check` boş dönmeli. Bilinen bir kimliği ara ve eski bir düzeltmenin
   güncel bağlamı etkilemediğini kontrol et. Ardından asıl kurulumu aynı adımlarla taşı.
5. Geri dönüş gerekirse uygulamayı durdur, yeni veritabanını ve WAL dosyalarını ayrı yerde koru.
   Önceki sürümü, çalışma alanını ve yükseltme öncesi yedeği birlikte geri yükle.
   Yedekten sonra yapılan yazmalar için ayrıca uzlaştırma gerekir.

## Doğrulama

```sh
python -m pytest -q tests/test_memory_integrity.py tests/test_hybrid_memory.py
```

Bu testler kontrollü model yanıtlarıyla veri bütünlüğünü ve görünürlüğü sınar.
Canlı model kalitesini ölçmek için aynı konuşmaları sabit model ve bağlam bütçesiyle karşılaştır.
Doğru kaynak isabetini, desteksiz iddiaları, p95 gecikmeyi ve tur başı maliyeti ayrı raporla.
