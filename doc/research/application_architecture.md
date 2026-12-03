# Архитектура настольного приложения

## Симуляция и журнал

`SimulationView` создаёт кнопки, форму, план операций и область локальных графиков в одном дереве Qt. `QBoxLayout` меняет направление по доступной ширине. План операций можно раскрыть под параметрами. Кнопка «Пуск» находится над прокруткой. Компоновкой и размерами дочерних элементов управляет их собственная страница. [Qt Layout Management](https://doc.qt.io/qt-6/layout.html)

Завершение расчёта поступает в GUI через очередь сигналов Qt. Модель и рабочие процессы работают с конфигурацией и расчётными данными. `simulation_journal.combine_segments` связывает завершённые отрезки в общую хронологию как чистое преобразование данных. Это преобразование используют рабочая серия и архив. [Qt Threads and QObjects](https://doc.qt.io/qt-6/threads-qobject.html)

## Книги и справочник

`spreadsheet_archive` читает оригиналы и передаёт типизированные строки по одному листу. `PostgresStorage` записывает пакет одной транзакцией и использует хеш оригинала вместе с именем входного архива и книги для повторных импортов. Хранятся исходные байты, происхождение и доступные значения. Чтение ограничено 50 МБ на распакованный архив, 2 000 000 ячеек и 50 МБ сериализованных данных на лист. [Транзакции PostgreSQL](https://www.postgresql.org/docs/17/tutorial-transactions.html)

`DatabaseBrowser` использует `QTableView` и `QAbstractTableModel`. Каталог содержит метаданные. Строки выбранного листа и расчётные графики запрашиваются по требованию. PostgreSQL работает в фоновом потоке, модель таблицы получает результат в GUI. [Qt Model/View Programming](https://doc.qt.io/qt-6/model-view-programming.html), [Qt QAbstractTableModel](https://doc.qt.io/qt-6/qabstracttablemodel.html)

`formula_reference` содержит выражения и расшифровки обозначений. `FormulaBrowser` набирает их через Mathtext, нумерует и открывает связанный раздел из справки параметра. Математические выражения, единицы и исходные ограничения сверяются с действующим кодом. Справочник работает локально. [Matplotlib Mathtext](https://matplotlib.org/stable/users/explain/text/mathtext.html), [Правила записи символов и единиц NIST](https://www.nist.gov/pml/special-publication-811/nist-guide-si-chapter-10-more-printing-and-using-symbols-and-numbers)
