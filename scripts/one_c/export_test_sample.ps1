#requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$Export,
    [string]$WarehouseName = 'Склад №1',
    [string]$PriceTypeName = 'Розничный тип цен'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$testDatabase = 'D:\TorgPred7_TEST'

function Assert-TestDatabase {
    if (-not (Test-Path -LiteralPath "$testDatabase\1Cv8.1CD" -PathType Leaf)) {
        throw "Не найдена тестовая база $testDatabase\1Cv8.1CD."
    }
    foreach ($path in @('D:\', $testDatabase, "$testDatabase\1Cv8.1CD")) {
        if ((Get-Item -LiteralPath $path).Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'Ссылки и перенаправления в пути тестовой базы не допускаются.'
        }
    }
    if (-not [type]::GetTypeFromProgID('V83.COMConnector')) {
        throw 'COMConnector 1С недоступен для этой разрядности PowerShell. Настройки системы не изменены.'
    }
}

function Invoke-OneCQuery($Connection, [string]$Text, [hashtable]$Parameters = @{}) {
    $query = $Connection.NewObject('Query')
    $query.Text = $Text
    foreach ($key in $Parameters.Keys) {
        $query.SetParameter($key, $Parameters[$key])
    }
    return $query.Execute().Select()
}

function Get-ReferenceId($Connection, $Reference) {
    return $Connection.String($Reference.UniqueIdentifier())
}

function Find-CatalogReference($Connection, [string]$Catalog, [string]$Name) {
    if ($Catalog -notin @('Склады', 'ТипыЦен')) { throw 'Недопустимый справочник.' }
    $text = @"
ВЫБРАТЬ ПЕРВЫЕ 2 Ссылка
ИЗ Справочник.$Catalog
ГДЕ Наименование = &Имя И НЕ ПометкаУдаления И НЕ ЭтоГруппа
"@
    $rows = Invoke-OneCQuery $Connection $text @{Имя = $Name}
    if (-not $rows.Next()) { throw "Не найдено: $Catalog / $Name" }
    $reference = $rows.Get(0)
    if ($rows.Next()) { throw "Найдено несколько записей: $Catalog / $Name. Нужен выбор по идентификатору." }
    return $reference
}

Assert-TestDatabase
Write-Host "Проверена папка: $testDatabase"
Write-Host 'COMConnector доступен. Подключение к базе ещё не выполнялось.'
if (-not $Export) {
    Write-Host 'Для выгрузки нужен отдельный запуск с параметром -Export.'
    exit 0
}

$credential = Get-Credential -UserName 'Администратор' -Message 'Вход только в тестовую копию 1С'
if ($null -eq $credential) { throw 'Вход отменён.' }
$connector = New-Object -ComObject V83.COMConnector
$connection = $null
try {
    $user = $credential.UserName.Replace('"', '""')
    $password = $credential.GetNetworkCredential().Password.Replace('"', '""')
    $connectionString = 'File="' + $testDatabase + '";Usr="' + $user + '";Pwd="' + $password + '";'
    try {
        $connection = $connector.Connect($connectionString)
    }
    catch {
        throw 'Не удалось подключиться к тестовой 1С. Проверьте пользователя, пароль, лицензию и разрядность COMConnector.'
    }
    finally {
        $password = $null
        $connectionString = $null
        $credential = $null
    }

    $warehouse = Find-CatalogReference $connection 'Склады' $WarehouseName
    $priceType = Find-CatalogReference $connection 'ТипыЦен' $PriceTypeName
    $moment = Get-Date
    $productQuery = @'
ВЫБРАТЬ ПЕРВЫЕ 10
    Ссылка, Код, Наименование, Артикул, БазоваяЕдиница,
    Родитель, ТипНоменклатуры, УчетПоДопХарактеристикам
ИЗ Справочник.Номенклатура
ГДЕ НЕ ЭтоГруппа И НЕ ПометкаУдаления И НЕ НеВыгружаетсяНаСайт
УПОРЯДОЧИТЬ ПО Код
'@
    $rows = Invoke-OneCQuery $connection $productQuery
    $references = $connection.NewObject('Array')
    $products = @()
    while ($rows.Next()) {
        $reference = $rows.Get(0)
        $references.Add($reference)
        $products += [ordered]@{
            external_1c_id = Get-ReferenceId $connection $reference
            code = [string]$rows.Get(1)
            name = [string]$rows.Get(2)
            sku = [string]$rows.Get(3)
            unit_id = Get-ReferenceId $connection ($rows.Get(4))
            unit_name = $connection.String($rows.Get(4))
            parent_id = Get-ReferenceId $connection ($rows.Get(5))
            source_product_type = $connection.String($rows.Get(6))
            uses_characteristics = [bool]$rows.Get(7)
        }
    }
    if ($products.Count -eq 0) { throw 'Подходящих товаров нет. Выгрузка не создана.' }

    $parameters = @{Товары = $references; Склад = $warehouse; ТипЦен = $priceType; Момент = $moment}
    $priceQuery = @'
ВЫБРАТЬ Номенклатура, ХарактеристикаНоменклатуры, ЕдиницаИзмерения, Цена, Валюта
ИЗ РегистрСведений.ЦеныКомпании.СрезПоследних(
    &Момент, Склад = &Склад И ТипЦен = &ТипЦен И Номенклатура В (&Товары))
'@
    $rows = Invoke-OneCQuery $connection $priceQuery $parameters
    $prices = @()
    while ($rows.Next()) {
        $prices += [ordered]@{
            product_external_1c_id = Get-ReferenceId $connection ($rows.Get(0))
            characteristic_id = Get-ReferenceId $connection ($rows.Get(1))
            unit_id = Get-ReferenceId $connection ($rows.Get(2))
            price = ([decimal]$rows.Get(3)).ToString([Globalization.CultureInfo]::InvariantCulture)
            source_currency = $connection.String($rows.Get(4))
        }
    }

    $balances = @{}
    foreach ($register in @('ОстаткиНоменклатуры', 'Резервы')) {
        $balanceQuery = @"
ВЫБРАТЬ Номенклатура, ХарактеристикаНоменклатуры, Фирма,
    СУММА(КоличествоОстаток) КАК Количество
ИЗ РегистрНакопления.$register.Остатки(
    &Момент, Склад = &Склад И Номенклатура В (&Товары))
СГРУППИРОВАТЬ ПО Номенклатура, ХарактеристикаНоменклатуры, Фирма
"@
        $rows = Invoke-OneCQuery $connection $balanceQuery $parameters
        $items = @()
        while ($rows.Next()) {
            $items += [ordered]@{
                product_external_1c_id = Get-ReferenceId $connection ($rows.Get(0))
                characteristic_id = Get-ReferenceId $connection ($rows.Get(1))
                company_id = Get-ReferenceId $connection ($rows.Get(2))
                quantity = ([decimal]$rows.Get(3)).ToString([Globalization.CultureInfo]::InvariantCulture)
            }
        }
        $balances[$register] = $items
    }

    $barcodeQuery = @'
ВЫБРАТЬ Владелец, Единица, ХарактеристикаНоменклатуры, Наименование, ШтрихКод13
ИЗ Справочник.ШтрихКоды
ГДЕ Владелец В (&Товары) И НЕ ПометкаУдаления И НЕ ЭтоГруппа
'@
    $rows = Invoke-OneCQuery $connection $barcodeQuery @{Товары = $references}
    $barcodes = @()
    while ($rows.Next()) {
        $barcodes += [ordered]@{
            product_external_1c_id = Get-ReferenceId $connection ($rows.Get(0))
            unit_id = Get-ReferenceId $connection ($rows.Get(1))
            characteristic_id = Get-ReferenceId $connection ($rows.Get(2))
            name = [string]$rows.Get(3)
            barcode13 = [string]$rows.Get(4)
        }
    }

    $sample = [ordered]@{
        format = 'grocerystore.one_c.diagnostic.v1'
        database = $testDatabase
        sampled_at = $moment.ToString('o')
        warehouse_id = Get-ReferenceId $connection $warehouse
        warehouse_name = $WarehouseName
        price_type_id = Get-ReferenceId $connection $priceType
        price_type_name = $PriceTypeName
        products = $products
        prices = $prices
        stocks = $balances['ОстаткиНоменклатуры']
        reserves = $balances['Резервы']
        barcodes = $barcodes
    }
    $outputPath = Join-Path ([IO.Path]::GetTempPath()) ('one_c_sample_' + [guid]::NewGuid() + '.json')
    $sample | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $outputPath -Encoding UTF8
    Write-Host "Готово: $outputPath"
    Write-Host "Товаров: $($products.Count); строк цен: $($prices.Count). На сайт данные не отправлялись."
}
finally {
    if ($null -ne $connection) { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($connection) }
    [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($connector)
}
