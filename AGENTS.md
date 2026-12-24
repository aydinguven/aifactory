# Kurallar

## Veritabanı kuralları (zorunlu)

- Tüm tablo adları `t_` ile başlar.
- Tüm index adları `x_` ile başlar (primary key ve unique index'ler dahil).
- Veritabanında foreign key tanımlanmaz. İlişki kontrolü, bağlı kayıtların silinmesi ve silmenin engellenmesi kodda, aynı transaction içinde yapılır.
- Function, procedure ve trigger oluşturulmaz. Bu işlemler her zaman kod içinde yapılır.

Uygulaması:

- Başka tabloya işaret eden sütun: `mapped_column(String(36), info=references("t_nodes", "RESTRICT"))` (`app/references.py`). Kural: `CASCADE`, `SET NULL` veya `RESTRICT`. `ForeignKey` kullanılmaz; `relationship` için `primaryjoin` yazılır.
- Başka tabloların işaret ettiği kayıtlar `session.delete()` ile silinir. Toplu `delete()` bu tablolarda hata verir.
- Index ve constraint adları `app/database.py` içindeki adlandırma kuralından gelir. Elle ad verilirse `x_` ile başlar ve 63 karakteri geçmez.
- Yeni şema değişikliği `app/migrations.py` içinde 45'ten devam eder ve `t_` adlarını kullanır. 1-43 arası adımlar eski adlarla çalışır, değiştirilmez.
- `tests/test_database_standard.py` bu kuralları denetler.
