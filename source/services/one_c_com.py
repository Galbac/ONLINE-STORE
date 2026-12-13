import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from uuid import UUID

from source.schemas.pydantic.one_c_bridge import OneCAvailabilityRequest, OneCBridgeOrderResponse
from source.services.one_c_bridge import OneCBridgeConflict, OneCBridgeError, allocate_order_amounts, normalize_guid


EMPTY_ID = str(UUID(int=0))


class OneCComGateway:
    def __init__(self, config, connection):
        self.config = config
        self.connection = connection

    def ref(self, catalog: str, value):
        return getattr(self.connection.Catalogs, catalog).GetRef(
            self.connection.NewObject("UUID", normalize_guid(value)),
        )

    def document_ref(self, document: str, value):
        return getattr(self.connection.Documents, document).GetRef(
            self.connection.NewObject("UUID", normalize_guid(value)),
        )

    def uid(self, reference) -> str:
        return normalize_guid(self.connection.String(reference.UniqueIdentifier()))

    def query(self, text: str, **parameters) -> list[dict]:
        query = self.connection.NewObject("Query")
        query.Text = text
        for name, value in parameters.items():
            query.SetParameter(name, value)
        result = query.Execute()
        names = [result.Columns.Get(i).Name for i in range(result.Columns.Count())]
        rows = result.Select()
        values = []
        while rows.Next():
            values.append({name: rows.Get(i) for i, name in enumerate(names)})
        return values

    def _parameters(self):
        return {
            "Склад": self.ref("Склады", self.config.warehouse_id),
            "ТипЦен": self.ref("ТипыЦен", self.config.price_type_id),
            "Фирма": self.ref("Организации", self.config.company_id),
        }

    def check_configuration(self):
        if str(self.connection.Metadata.Name) != "ТорговоеПредприятие7":
            raise OneCBridgeConflict("Ожидается конфигурация ТорговоеПредприятие7")
        if str(self.connection.Metadata.Version) != "7.0.48.1":
            raise OneCBridgeConflict("Для этой версии конфигурации адаптер ещё не проверен")
        parameters = self._parameters()
        for catalog, key in (("Склады", "Склад"), ("ТипыЦен", "ТипЦен"), ("Организации", "Фирма")):
            rows = self.query(
                f"ВЫБРАТЬ Ссылка ИЗ Справочник.{catalog} ГДЕ Ссылка = &Ссылка И НЕ ПометкаУдаления",
                Ссылка=parameters[key],
            )
            if len(rows) != 1:
                raise OneCBridgeConflict(f"Не найден настроенный элемент: {catalog}")
        price_type = parameters["ТипЦен"]
        if str(price_type.ВалютаЦены.Код) not in {"643", "810", "RUB"}:
            raise OneCBridgeConflict("Поддерживаются только цены в рублях")
        if not price_type.ЦенаВключаетНДС or price_type.Рассчитывается:
            raise OneCBridgeConflict("Нужен прямой тип цен с включённым НДС")

    def products(self, *, limit=None, ids=None):
        parameters = {}
        first = f"ПЕРВЫЕ {int(limit)}" if limit else ""
        where = "НЕ ЭтоГруппа И ТипНоменклатуры = ЗНАЧЕНИЕ(Перечисление.ТипыНоменклатуры.Товар)"
        if ids is not None:
            if not ids:
                return []
            references = self.connection.NewObject("Array")
            for value in ids:
                references.Add(self.ref("Номенклатура", value))
            parameters["Товары"] = references
            where += " И Ссылка В (&Товары)"
        rows = self.query(f"""
            ВЫБРАТЬ {first} Ссылка, Наименование, Артикул, ОсновнойШтрихКод,
                БазоваяЕдиница.Наименование КАК Единица,
                УчетПоДопХарактеристикам, ПометкаУдаления, НеВыгружаетсяНаСайт
            ИЗ Справочник.Номенклатура ГДЕ {where} УПОРЯДОЧИТЬ ПО Код
        """, **parameters)
        return [{
            "id": self.uid(row["Ссылка"]), "name": str(row["Наименование"]),
            "sku": str(row["Артикул"]), "barcode": self.connection.String(row["ОсновнойШтрихКод"]),
            "unit": str(row["Единица"]), "uses_characteristics": bool(row["УчетПоДопХарактеристикам"]),
            "deleted": bool(row["ПометкаУдаления"]), "excluded": bool(row["НеВыгружаетсяНаСайт"]),
        } for row in rows]

    def values(self, ids):
        values = {normalize_guid(key): {"price": None, "stock": Decimal(0), "reserved": Decimal(0)} for key in ids}
        if not ids:
            return values
        references = self.connection.NewObject("Array")
        for key in values:
            references.Add(self.ref("Номенклатура", key))
        parameters = {**self._parameters(), "Товары": references, "Момент": datetime.now()}
        prices = self.query("""
            ВЫБРАТЬ Номенклатура, Цена, Валюта.Код КАК КодВалюты
            ИЗ РегистрСведений.ЦеныКомпании.СрезПоследних(
                &Момент, Склад = &Склад И ТипЦен = &ТипЦен И Номенклатура В (&Товары))
            ГДЕ ЕдиницаИзмерения = Номенклатура.БазоваяЕдиница
                И ХарактеристикаНоменклатуры = ЗНАЧЕНИЕ(Справочник.ХарактеристикиНоменклатуры.ПустаяСсылка)
        """, **parameters)
        for row in prices:
            key = self.uid(row["Номенклатура"])
            if values[key]["price"] is not None:
                raise OneCBridgeConflict("Получено несколько цен для одной базовой единицы")
            if str(row["КодВалюты"]) not in {"643", "810", "RUB"}:
                raise OneCBridgeConflict("Цена товара задана не в рублях")
            values[key]["price"] = Decimal(str(row["Цена"]))
        for register, target in (("ОстаткиНоменклатуры", "stock"), ("Резервы", "reserved")):
            rows = self.query(f"""
                ВЫБРАТЬ Номенклатура, СУММА(КоличествоОстаток) КАК Количество
                ИЗ РегистрНакопления.{register}.Остатки(
                    &Момент, Склад = &Склад И Фирма = &Фирма И Номенклатура В (&Товары)
                    И ХарактеристикаНоменклатуры = ЗНАЧЕНИЕ(Справочник.ХарактеристикиНоменклатуры.ПустаяСсылка))
                СГРУППИРОВАТЬ ПО Номенклатура
            """, **parameters)
            for row in rows:
                values[self.uid(row["Номенклатура"])][target] = Decimal(str(row["Количество"]))
        return values

    def _lock_warehouse(self):
        # One transaction serializes bridge writers and locks stock/reserve ranges before checking.
        lock = self.connection.NewObject("DataLock")
        for table in ("Справочник.Склады", "РегистрНакопления.ОстаткиНоменклатуры", "РегистрНакопления.Резервы"):
            element = lock.Add(table)
            element.Mode = self.connection.DataLockMode.Exclusive
            element.SetValue("Ссылка" if table.startswith("Справочник") else "Склад", self.ref("Склады", self.config.warehouse_id))
        lock.Lock()
        return lock

    def _existing_order(self, key):
        return self.query("""
            ВЫБРАТЬ Ссылка, Комментарий, ОтмененНаСайте, ПометкаУдаления
            ИЗ Документ.ЗаказПокупателя
            ГДЕ НомерЗаказаНаСайте = &Ключ И Склад = &Склад И Фирма = &Фирма
        """, Ключ=key, **self._parameters())

    @staticmethod
    def _fingerprint(order):
        # Delivery/payment/status transitions do not change the reserved basket.
        data = sorted((i.product_external_1c_id, str(i.quantity.normalize()), str(i.price.normalize()),
                       str(i.final_price.normalize()), i.unit) for i in order.items)
        totals = (str(order.totals.final_price.normalize()), str(order.totals.delivery_price.normalize()))
        details = {"customer": order.customer.model_dump(mode="json"), "delivery": order.delivery.model_dump(mode="json")}
        return hashlib.sha256(json.dumps([data, totals, details], ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def sync_order(self, order, service):
        if any(item.product_external_1c_id is None for item in order.items):
            raise OneCBridgeConflict("У товара отсутствует идентификатор 1С")
        key = f"{self.config.site_key}:{order.id}"
        if len(key) > 20:
            raise OneCBridgeConflict("Идентификатор заказа длиннее поля НомерЗаказаНаСайте")
        marker = f"GroceryStore:{self._fingerprint(order)}"
        self.connection.BeginTransaction()
        try:
            if not self.connection.TransactionActive():
                raise OneCBridgeConflict("COM-соединение не сохранило транзакцию; запись запрещена")
            lock = self._lock_warehouse()
            found = self._existing_order(key)
            if len(found) > 1:
                raise OneCBridgeConflict("Найдено несколько заказов 1С с одним внешним идентификатором")
            existing = found[0] if found else None
            if existing and (existing["ПометкаУдаления"] or not str(existing["Комментарий"]).startswith("GroceryStore:")):
                raise OneCBridgeConflict("Заказ 1С удалён или создан другим механизмом обмена")
            if order.status == "cancelled" or order.sync_status == "pending_cancel":
                if existing:
                    self._cancel(existing["Ссылка"])
                    reference = existing["Ссылка"]
                else:
                    # Persist a cancellation tombstone; a delayed create must not resurrect it.
                    document = self._new_order(order, key, marker)
                    document.ОтмененНаСайте = True
                    document.СтатусЗаказаПокупателя = self.connection.Enums.СтатусыЗаказовПокупателей.Отменен
                    document.Write()
                    reference = document.Ref
                response = OneCBridgeOrderResponse(external_1c_id=self.uid(reference), status="cancelled")
            elif existing:
                if existing["ОтмененНаСайте"]:
                    raise OneCBridgeConflict("Нельзя повторно создать отменённый заказ")
                if not str(existing["Комментарий"]).startswith(marker + "\n"):
                    raise OneCBridgeConflict("Состав заказа уже изменён; требуется ручное согласование")
                response = OneCBridgeOrderResponse(external_1c_id=self.uid(existing["Ссылка"]), status="reserved")
            else:
                if order.status in {"completed", "delivered", "done"}:
                    raise OneCBridgeConflict("Завершённый заказ без связи с 1С требует ручной сверки")
                request = OneCAvailabilityRequest(
                    warehouse_external_1c_id=self.config.warehouse_id,
                    items=[{"product_external_1c_id": i.product_external_1c_id,
                            "quantity": i.quantity, "price": i.price, "unit": i.unit} for i in order.items],
                )
                available = service.availability(request)
                if not available.available:
                    raise OneCBridgeConflict("Цена или остаток изменились до резервирования в 1С")
                document = self._new_order(order, key, marker)
                amounts = allocate_order_amounts(order)
                for item, amount in zip(order.items, amounts):
                    product = self.ref("Номенклатура", item.product_external_1c_id)
                    line = document.Товары.Add()
                    line.Номенклатура = product
                    line.Единица = product.БазоваяЕдиница
                    line.Коэффициент = Decimal(1)
                    line.Количество = item.quantity
                    if item.final_price < 0 or item.final_price > item.price * item.quantity:
                        raise OneCBridgeConflict("Некорректная итоговая стоимость строки")
                    line.РозничнаяЦена = item.price
                    line.РозничнаяСумма = (item.price * item.quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    line.СуммаСкидки = line.РозничнаяСумма - amount
                    line.ПроцентСкидки = (line.СуммаСкидки / line.РозничнаяСумма * 100) if line.РозничнаяСумма else 0
                    line.Всего = amount
                    line.СтавкаНДС = product.СтавкаНДС
                    rate = Decimal(str(product.СтавкаНДС.ПроцентНДС))
                    if not rate.is_finite() or rate < 0:
                        raise OneCBridgeConflict("Некорректная ставка НДС товара")
                    line.СуммаНДС = (amount * rate / (100 + rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if order.totals.delivery_price:
                    delivery = self.ref("Номенклатура", self.config.delivery_service_id)
                    if delivery.DeletionMark or delivery.ТипНоменклатуры != self.connection.Enums.ТипыНоменклатуры.Услуга:
                        raise OneCBridgeConflict("Не найдена настроенная услуга доставки")
                    line = document.Услуги.Add()
                    line.Услуга = delivery
                    line.Количество = 1
                    line.РозничнаяЦена = order.totals.delivery_price
                    line.РозничнаяСумма = order.totals.delivery_price
                    line.Всего = order.totals.delivery_price
                    line.СтавкаНДС = delivery.СтавкаНДС
                    rate = Decimal(str(delivery.СтавкаНДС.ПроцентНДС))
                    if not rate.is_finite() or rate < 0:
                        raise OneCBridgeConflict("Некорректная ставка НДС доставки")
                    line.СуммаНДС = (order.totals.delivery_price * rate / (100 + rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                document.СуммаДокумента = order.totals.final_price
                document.Write()
                saved = document.Ref.GetObject()
                if Decimal(str(saved.СуммаДокумента)) != order.totals.final_price or saved.Товары.Count() != len(order.items):
                    raise OneCBridgeConflict("Обработчики 1С изменили итог заказа; операция отменена")
                for index, (item, amount) in enumerate(zip(order.items, amounts)):
                    row = saved.Товары.Get(index)
                    if (
                        self.uid(row.Номенклатура) != normalize_guid(item.product_external_1c_id)
                        or Decimal(str(row.Количество)) != item.quantity
                        or Decimal(str(row.Всего)) != amount
                    ):
                        raise OneCBridgeConflict("Обработчики 1С изменили строки заказа; операция отменена")
                reservation = self.connection.Documents.Резервирование.CreateDocument()
                reservation.Fill(document.Ref)
                reservation.Date = datetime.now()
                reservation.Склад = document.Склад
                reservation.Фирма = document.Фирма
                reservation.ТорговыйОбъект = document.ТорговыйОбъект
                reservation.Автор = document.Автор
                reservation.ДокументОснование = document.Ref
                reservation.Товары.Clear()
                for i in order.items:
                    product = self.ref("Номенклатура", i.product_external_1c_id)
                    line = reservation.Товары.Add()
                    line.Номенклатура = product
                    line.Единица = product.БазоваяЕдиница
                    line.Коэффициент = Decimal(1)
                    line.Количество = i.quantity
                reservation.Write(self.connection.DocumentWriteMode.Posting)
                reserved = self.query("""
                    ВЫБРАТЬ Номенклатура, СУММА(КоличествоОстаток) КАК Количество
                    ИЗ РегистрНакопления.Резервы.Остатки(, Склад = &Склад И Фирма = &Фирма И Документ = &Заказ)
                    СГРУППИРОВАТЬ ПО Номенклатура
                """, Заказ=document.Ref, **self._parameters())
                actual = {self.uid(r["Номенклатура"]): Decimal(str(r["Количество"])) for r in reserved}
                expected = {normalize_guid(i.product_external_1c_id): i.quantity for i in order.items}
                if actual != expected:
                    raise OneCBridgeConflict("Проведение документа не создало ожидаемый резерв; операция отменена")
                response = OneCBridgeOrderResponse(
                    external_1c_id=self.uid(document.Ref),
                    reservation_external_1c_id=self.uid(reservation.Ref), status="reserved",
                )
            self.connection.CommitTransaction()
            return response
        except Exception:
            if self.connection.TransactionActive():
                self.connection.RollbackTransaction()
            raise

    def _new_order(self, order, key, marker):
        template = self.document_ref("ЗаказПокупателя", self.config.order_template_id).GetObject()
        if template is None or template.DeletionMark:
            raise OneCBridgeConflict("Не найден проверенный шаблон заказа")
        document = template.Copy()
        if self.uid(document.Склад) != str(self.config.warehouse_id) or self.uid(document.Фирма) != str(self.config.company_id):
            raise OneCBridgeConflict("Склад/фирма шаблона не соответствует настройкам")
        if self.uid(document.ТипЦен) != str(self.config.price_type_id):
            raise OneCBridgeConflict("Тип цен шаблона не соответствует настройкам")
        if document.ВариантРасчетаНДС != self.connection.Enums.ВариантыРасчетаНДС.ВСумме:
            raise OneCBridgeConflict("Шаблон должен использовать НДС в сумме")
        if str(document.Валюта.Код) not in {"643", "810", "RUB"}:
            raise OneCBridgeConflict("Валюта шаблона должна быть RUB")
        document.Date = datetime.now()
        document.Товары.Clear()
        document.Услуги.Clear()
        document.ПредварительныеОплаты.Clear()
        document.СуммаДокумента = Decimal(0)
        document.НомерЗаказаНаСайте = key
        document.ДатаЗаказаНаСайте = order.created_at.replace(tzinfo=None) if order.created_at else datetime.now()
        document.ОтмененНаСайте = False
        document.АдресДоставки = order.delivery.address or ""
        document.Комментарий = marker + "\n" + f"{order.order_number}; {order.customer.name}; {order.customer.phone}"
        return document

    def _cancel(self, reference):
        document = reference.GetObject()
        if document.ОтмененНаСайте:
            return
        if document.Posted:
            raise OneCBridgeConflict("Заказ уже проведён в 1С; отмена требует согласования сотрудником")
        remaining_query = """
            ВЫБРАТЬ Номенклатура, ХарактеристикаНоменклатуры, СУММА(КоличествоОстаток) КАК Количество
            ИЗ РегистрНакопления.Резервы.Остатки(, Склад = &Склад И Фирма = &Фирма И Документ = &Заказ)
            СГРУППИРОВАТЬ ПО Номенклатура, ХарактеристикаНоменклатуры
        """
        rows = self.query(remaining_query, Заказ=reference, **self._parameters())
        if any(Decimal(str(r["Количество"])) < 0 for r in rows):
            raise OneCBridgeConflict("Обнаружен отрицательный резерв; требуется ручная проверка")
        if rows:
            release = self.connection.Documents.СнятиеСРезерва.CreateDocument()
            release.Fill(reference)
            release.Date = datetime.now()
            for name in ("Склад", "Фирма", "ТорговыйОбъект", "Автор"):
                setattr(release, name, getattr(document, name))
            release.ДокументОснование = reference
            release.Товары.Clear()
            for row in rows:
                if Decimal(str(row["Количество"])) == 0:
                    continue
                line = release.Товары.Add()
                line.Номенклатура = row["Номенклатура"]
                line.ХарактеристикаНоменклатуры = row["ХарактеристикаНоменклатуры"]
                line.Единица = row["Номенклатура"].БазоваяЕдиница
                line.Коэффициент = Decimal(1)
                line.Количество = row["Количество"]
            release.Write(self.connection.DocumentWriteMode.Posting)
            remaining = self.query(remaining_query, Заказ=reference, **self._parameters())
            if any(Decimal(str(row["Количество"])) != 0 for row in remaining):
                raise OneCBridgeConflict("Снятие резерва не подтверждено регистром; операция отменена")
        document.ОтмененНаСайте = True
        document.СтатусЗаказаПокупателя = self.connection.Enums.СтатусыЗаказовПокупателей.Отменен
        document.Write()


@contextmanager
def connect_one_c(config):
    if os.name != "nt":
        raise OneCBridgeError("COM-адаптер работает только на Windows с установленной 1С")
    database = Path(config.database_path)
    if not database.is_absolute() or not (database / "1Cv8.1CD").is_file():
        raise OneCBridgeError("Не найдена файловая база 1С")
    if not config.allow_production_database and database.name.casefold() != "torgpred7_test":
        raise OneCBridgeError("Разрешена только тестовая база TorgPred7_TEST")
    database_file = database / "1Cv8.1CD"
    if any(p.is_symlink() or p.is_junction() for p in (database_file, database, *database.parents)) or database_file.stat().st_nlink > 1:
        raise OneCBridgeError("Ссылки в пути базы не допускаются")
    import pythoncom
    import win32com.client

    def quote(value):
        return '"' + str(value).replace('"', '""') + '"'

    pythoncom.CoInitialize()
    connection = connector = gateway = None
    try:
        connector = win32com.client.Dispatch("V83.COMConnector")
        try:
            connection = connector.Connect(
                f"File={quote(database)};Usr={quote(config.user)};Pwd={quote(config.password.get_secret_value())};",
            )
        except Exception:
            raise OneCBridgeError("Не удалось подключиться к 1С; проверьте пользователя, лицензию и COMConnector") from None
        gateway = OneCComGateway(config, connection)
        gateway.check_configuration()
        yield gateway
    finally:
        if gateway is not None:
            gateway.connection = None
        connection = connector = None
        pythoncom.CoUninitialize()
