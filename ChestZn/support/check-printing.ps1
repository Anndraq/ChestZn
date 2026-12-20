<#
.SYNOPSIS
Проверяет службу печати и видимые текущему пользователю очереди Windows.
.DESCRIPTION
Запуск на ПК оператора из PowerShell: .\check-printing.ps1
Только чтение, без прав администратора, без чтения заданий, БД и логов.
При прямой печати по IP отсутствие очереди Windows само по себе не означает,
что принтер неисправен. Физический выход этикетки не проверяется.
Коды: 0 — служба работает и есть очереди; 1 — служба не работает или нет
очередей; 2 — часть диагностики недоступна. Это не проверка готовности поста.
#>
[CmdletBinding()]
param()

$result = 0
Write-Output 'Dotmark: диагностика печати. Настройки и задания не изменяются.'
try {
    $service = Get-Service -Name Spooler -ErrorAction Stop
    Write-Output ("Служба печати (Spooler): {0}" -f $service.Status)
    if ($service.Status -ne 'Running') {
        Write-Output 'Служба не работает. Не повторяйте печать вслепую; обратитесь к администратору.'
        $result = 1
    }
} catch {
    Write-Output 'Не удалось проверить службу печати. Это не подтверждает, что она остановлена.'
    $result = 2
}
try {
    if (Get-Command Get-Printer -ErrorAction SilentlyContinue) {
        $printers = @(Get-Printer -ErrorAction Stop | Select-Object Name,DriverName,PrinterStatus)
    } else {
        $printers = @(Get-CimInstance -ClassName Win32_Printer -Property Name,DriverName,WorkOffline -ErrorAction Stop |
            Select-Object Name,DriverName,@{Name='PrinterStatus';Expression={
                if ($_.WorkOffline -eq $true) { 'Автономная очередь' } else { 'Не проверен' }
            }})
    }
    if ($printers.Count -eq 0) {
        Write-Output 'В этой учётной записи не найдены очереди Windows. Проверьте подключение и драйвер.'
        if ($result -eq 0) { $result = 1 }
    } else {
        Write-Output 'Очереди Windows, включая виртуальные:'
        foreach ($p in $printers | Sort-Object Name) {
            Write-Output ("  {0} | Драйвер: {1} | Состояние по Windows: {2}" -f $p.Name,$p.DriverName,$p.PrinterStatus)
        }
    }
} catch {
    Write-Output 'Не удалось прочитать список очередей Windows. Это не означает, что принтеров нет.'
    $result = 2
}
Write-Output 'Сверьте имя очереди с привязкой сканера и принтера на этом посту.'
Write-Output 'Перед повтором проверьте задание в Dotmark, очередь Windows и вышла ли этикетка.'
exit $result
