---
description: Остановить ожидание агента и закрыть приложение «Ядро» (локальная команда)
model: opencode/hy4-flash-free
---

Быстрая команда. Сначала отправляет в канал `\\.\pipe\yadro-agent-v1` команду `stop_wait`: текущий `wait --forever` завершается ошибкой `stopped`, и `/o/yadro-start` выходит из цикла. Затем отправляет `quit` — приложение «Ядро» закрывает окно и завершает процесс. Готовые `Yadro.exe` и `yadro_agent.exe` лежат в `C:\My_projects\_agent-kit\bin`, Python и Poetry не нужны. Все команды запускай в каталоге `C:\My_projects\Yadro`.

1. Останови ожидание: `& 'C:\My_projects\_agent-kit\bin\yadro_agent.exe' stop`.
   - `{"status":"ok","stopping":true}` — ожидание остановлено, подожди до 0.5 с.
   - `{"status":"error","error":"unknown_command", ...}` — окно запущено со старой версией без `stop_wait`: сообщи, что нужно перезапустить приложение.
   - `{"status":"error","error":"channel_unavailable", ...}` — приложение уже закрыто: считай ожидание завершённым и переходи к п. 4.
2. Закрой приложение: `& 'C:\My_projects\_agent-kit\bin\yadro_agent.exe' close`.
   - `{"status":"ok","closing":true}` — окно закрывается, процесс завершается.
   - `"error":"unknown_command"` — в запущенном окне нет команды `quit`: сообщи, что для закрытия нужно обновить приложение и перезапустить его.
   - `"error":"channel_unavailable"` — канал уже недоступен, приложение закрыто: этого достаточно.
3. Проверь, что процесса `Yadro.exe` из `C:\My_projects\_agent-kit\bin` больше нет (`Get-Process Yadro -ErrorAction SilentlyContinue`; при сомнении сверь путь исполняемого файла через `Get-CimInstance Win32_Process`). Если он остался — заверши его штатно, не убивая другие приложения.
4. Выведи короткую строку «Ожидание запросов остановлено, приложение «Ядро» закрыто» (или реальную причину из п. 1–2).
5. Ничего не коммить без явной просьбы пользователя.
