/* Проверки размеров контролов и прокрутки. Все обращения к API изолированы от роутера. */
window.dnsTestRequests = [];
window.fetch = async (url, opts = {}) => {
    let body = {success: true};
    window.dnsLastHeaders = opts.headers || {};
    if (url === '/api/router/settings') body.settings = {has_password: false};
    else if (url === '/api/sites') body.sites = [];
    else if (url === '/api/router/overview') Object.assign(body, {system: {model: 'Тестовый роутер', release: '5.0'}, interfaces: [],
        groups: state.groups, limit: 300, default_interface: ''});
    else if (url === '/api/router/dns-routes/update') {
        const payload = JSON.parse(opts.body);
        window.dnsTestRequests.push({url, payload});
        if (window.dnsOptionsFail) return {ok: false, json: async () => ({success: false, error: 'Параметры не подтверждены'})};
        const rule = state.groups.flatMap((g) => g.routes).find((r) => r.index === payload.index);
        Object.assign(rule, {auto: payload.auto, reject: payload.reject});
        body.route = {...rule};
    }
    else if (url === '/api/router/groups/merge') {
        const payload = JSON.parse(opts.body);
        window.dnsTestRequests.push({url, payload});
        state.groups = state.groups.filter((g) => !payload.sources.includes(g.name));
        body.message = 'Объединено';
    }
    else if (url === '/api/router/dns-routes/toggle' || url === '/api/routers/select') {
        const payload = JSON.parse(opts.body);
        window.dnsTestRequests.push({url, payload, headers: opts.headers});
        if (url === '/api/routers/select') body.settings = {...state.settings, active_router: payload.id, has_password: true};
        else body.message = `Выключено правил: ${payload.indices.length}`;
    }
    else if (opts.method === 'DELETE' && url.endsWith('/entries')) {
        const payload = JSON.parse(opts.body);
        window.dnsTestRequests.push({url, payload});
        if (window.dnsTestDelay) await new Promise((resolve) => { window.dnsTestResolve = resolve; });
        if (window.dnsTestFail) return {ok: false, json: async () => ({success: false, error: 'Ошибка тестового роутера'})};
        const name = decodeURIComponent(url.split('/')[4]);
        const group = state.groups.find((g) => g.name === name);
        body.group = {...group, entries: [...group.entries]};
    }
    return {ok: true, json: async () => body};
};

window.addEventListener('load', async () => {
    const report = [];
    let failures = 0;
    const check = (condition, name) => { report.push(`${condition ? 'OK' : 'FAIL'} ${name}`); if (!condition) failures++; };
    const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
    const route = (index, auto = true, reject = true) => ({index, enabled: true, auto, reject,
        interface: 'Wireguard0', interface_up: true,
        interface_title: 'Очень длинное название VPN подключения · Wireguard для всех приложений'});
    const group = (index, count = 90) => ({name: `domain-list${index}`, title: `Список ${index}`, description: '',
        entries: Array.from({length: count}, (_, n) => `domain-${index}-${String(n).padStart(3, '0')}.example.org`),
        count, limit: 300, routes: [route(index)]});
    const card = (name) => $(`.group[data-name="${name}"]`);
    const removeButton = (name, entry) => $(`[data-action="entry-remove"][data-entry="${entry}"]`, card(name));
    try {
        await tick();
        $$('.view').forEach((v) => v.classList.toggle('active', v.id === 'view-dns'));
        renderGroups();
        const connect = $('#groups [data-action="settings"]');
        check(connect?.getBoundingClientRect().bottom <= innerHeight && !$('#view-dns .toolbar').offsetHeight,
              'На первом экране видна кнопка подключения, недоступные действия скрыты');
        state.settings = {has_password: true};
        state.connected = true;
        state.groups = [group(1, 8), group(2, 8)];
        state.groups[1].routes = [route(2, false, false), {...route(3, true, false), interface_title: 'VPN'}];
        const box = $('#groups');
        for (const width of [320, 380, 430, 620, 780, 1180]) {
            box.style.width = `${width}px`;
            renderGroups();
            await tick();
            let inside = true, separate = true;
            for (const row of $$('.route', box)) {
                const bounds = row.getBoundingClientRect();
                const controls = $$('button, label.switch', row).map((el) => el.getBoundingClientRect());
                inside &&= controls.every((r) => r.left >= bounds.left && r.right <= bounds.right && r.top >= bounds.top && r.bottom <= bounds.bottom);
                for (let a = 0; a < controls.length; a++) for (let b = a + 1; b < controls.length; b++) {
                    const x = controls[a], y = controls[b];
                    separate &&= !(x.left < y.right - 1 && x.right > y.left + 1 && x.top < y.bottom - 1 && x.bottom > y.top + 1);
                }
                const trash = $('[data-action="route-delete"]', row);
                const rect = trash.getBoundingClientRect();
                inside &&= rect.width >= 28 && rect.height >= 28;
            }
            check(inside, `Все кнопки правила доступны внутри строки при ширине ${width}px`);
            check(separate, `Название и кнопки не перекрываются при ширине ${width}px`);
        }

        box.style.width = '1180px';
        state.groups = Array.from({length: 15}, (_, n) => group(n + 1));
        renderGroups();
        await tick();
        const target = state.groups[7];
        let targetCard = card(target.name);
        let chips = $('.chips', targetCard);
        window.scrollTo(0, targetCard.offsetTop - 140);
        chips.scrollTop = 430;
        const entry = target.entries[14];
        const draft = $('.group-add input', targetCard);
        draft.value = 'unfinished.example.net';
        const beforeY = window.scrollY, beforeInner = chips.scrollTop;
        const beforePositions = new Map($$('.group', box).map((c) => [c.dataset.name, {node: c, parent: c.parentElement}]));
        check(beforeY > 200 && beforeInner > 0, 'Перед удалением страница и список доменов прокручены');
        window.dnsTestDelay = true;
        removeButton(target.name, entry).click();
        await tick();
        check(!target.entries.includes(entry) && !removeButton(target.name, entry), 'Клик удаляет нужный домен до ответа API');
        check(Math.abs(window.scrollY - beforeY) <= 1, 'Удаление сохраняет прокрутку страницы');
        check(Math.abs($('.chips', card(target.name)).scrollTop - beforeInner) <= 1, 'Удаление сохраняет прокрутку внутри списка доменов');
        check([...beforePositions].every(([name, old]) => card(name) === old.node && card(name).parentElement === old.parent), 'Карточки остаются в прежних колонках и сохраняют DOM');
        check($('.group-add input', card(target.name)).value === 'unfinished.example.net', 'Удаление сохраняет незавершённый ввод домена');
        window.dnsTestResolve();
        await tick();
        window.dnsTestDelay = false;
        check(Math.abs(window.scrollY - beforeY) <= 1 && Math.abs($('.chips', card(target.name)).scrollTop - beforeInner) <= 1,
              'Ответ API не меняет прокрутку');
        check(window.dnsTestRequests[0].payload.entries[0] === entry, 'API получает удаляемый домен');

        chips = $('.chips', card(target.name));
        const failedEntry = target.entries[14];
        const failY = window.scrollY, failInner = chips.scrollTop;
        window.dnsTestFail = true;
        await removeEntry(target.name, failedEntry);
        check(target.entries.includes(failedEntry) && !!removeButton(target.name, failedEntry), 'При ошибке роутера домен восстанавливается');
        check(Math.abs(window.scrollY - failY) <= 1 && Math.abs($('.chips', card(target.name)).scrollTop - failInner) <= 1,
              'Откат после ошибки сохраняет обе прокрутки');
        window.dnsTestFail = false;

        // Раскрытый список превышает высоту окна: удаление не должно сворачивать его.
        state.expanded.add(target.name);
        renderGroups();
        targetCard = card(target.name);
        const expandedEntry = target.entries[45];
        removeButton(target.name, expandedEntry).scrollIntoView({block: 'center'});
        const expandedY = window.scrollY;
        await removeEntry(target.name, expandedEntry);
        check(card(target.name).classList.contains('expanded') && Math.abs(window.scrollY - expandedY) <= 1,
              'Раскрытый список остаётся раскрытым и сохраняет положение страницы');

        // Удаление последней записи переключает пустое состояние без скачка страницы.
        target.entries = ['last.example.net']; target.count = 1;
        state.expanded.delete(target.name);
        renderGroups();
        window.scrollTo(0, card(target.name).offsetTop - 140);
        const lastY = window.scrollY;
        await removeEntry(target.name, 'last.example.net');
        check(!!$('.chips-empty', card(target.name)) && Math.abs(window.scrollY - lastY) <= 1,
              'Удаление последнего домена показывает пустой список без скачка страницы');

        // Вид «списком» и объединение списков.
        state.groups = [group(1, 6), group(2, 4), group(3, 3)];
        state.expanded.clear();
        box.style.width = '1180px';
        actions['dns-view']({dataset: {view: 'list'}});
        const row = (name) => $(`.glist-row[data-name="${name}"]`, box);
        check(!!$('.glist', box) && $$('.glist-row', box).length === 3 && !$('.group', box) && storage('s4r-dns-view') === 'list', 'Списки отображаются строками');
        check(!$('.chips', row('domain-list1')), 'Строка по умолчанию свёрнута');
        $('[data-action="group-row-toggle"]', row('domain-list1')).click();
        check($$('.chip', row('domain-list1')).length === 6 && !!$('.route', row('domain-list1')), 'Строка раскрывается и показывает правила и записи');
        $('.group-add input', row('domain-list1')).value = 'draft.example.com';
        renderGroups();
        check($('.group-add input', row('domain-list1')).value === 'draft.example.com', 'Обновление сохраняет незавершённый ввод в строке');
        for (const name of ['domain-list1', 'domain-list2']) {
            const box2 = $('[data-action="group-select"]', row(name));
            box2.checked = true;
            box2.dispatchEvent(new Event('change', {bubbles: true}));
        }
        check(!$('#dns-bulk').hidden && $('#dns-bulk-count').textContent.includes('2') && !$('[data-action="dns-merge"]').disabled,
              'Выбранные списки показывают панель объединения');
        $('[data-action="dns-merge"]').click();
        const mergeForm = $('#dns-merge-form');
        check(!!mergeForm && $$('input[name=target]', mergeForm).length === 2 && $('.notice b', mergeForm).textContent === '10',
              'Окно объединения показывает выбранные списки и итоговое число записей');
        mergeForm.querySelector('input[value="domain-list2"]').click();
        check(mergeForm.title.value === 'Список 2', 'Название берётся из выбранного основного списка');
        mergeForm.requestSubmit();
        for (let n = 0; n < 25 && $('#dns-merge-form'); n++) await tick();
        const mergeCall = window.dnsTestRequests.find((r) => r.url === '/api/router/groups/merge');
        check(mergeCall?.payload.target === 'domain-list2' && JSON.stringify(mergeCall.payload.sources) === '["domain-list1"]'
              && !state.groupSelected.size && $$('.glist-row', box).length === 2, 'Объединение отправляет основной и удаляемые списки');
        actions['dns-view']({dataset: {view: 'cards'}});
        check(!!$('.group', box) && !$('.glist', box) && storage('s4r-dns-view') === 'cards', 'Можно вернуться к карточкам');

        // «Выбрать все» и массовое включение/выключение правил выбранных списков.
        state.groups = [group(1, 3), group(2, 3), group(3, 3)];
        state.groups[2].routes = [];
        state.groupSelected.clear();
        renderGroups();
        const master = $('#dns-check-all');
        check(!master.closest('.select-all').hidden && !master.checked && !master.indeterminate && $('#dns-bulk').hidden,
              'Флажок «Выбрать все» виден, пока ничего не выбрано');
        master.click();
        check(state.groupSelected.size === 3 && master.checked && !$('#dns-bulk').hidden && $('#dns-select-all-link').hidden,
              'Флажок выбирает все списки и показывает панель действий');
        master.click();
        check(!state.groupSelected.size && $('#dns-bulk').hidden, 'Повторный клик снимает выбор');
        $('[data-action="group-select"]').click();
        const link = $('#dns-select-all-link');
        check(master.indeterminate && !link.hidden && link.textContent.includes('(3)') && $('#dns-bulk-count').textContent.includes('из 3'),
              'При частичном выборе флажок «наполовину», есть ссылка «Выбрать все»');
        link.click();
        check(state.groupSelected.size === 3 && link.hidden, 'Ссылка «Выбрать все» выбирает все списки');
        $('[data-action="dns-disable-selected"]').click();
        for (let n = 0; n < 10 && state.groups[0].routes[0].enabled; n++) await tick();
        const toggleCall = window.dnsTestRequests.find((r) => r.url === '/api/router/dns-routes/toggle');
        check(toggleCall?.payload.enabled === false && toggleCall.payload.indices.map(String).join(',') === '1,2'
              && state.groups.every((g) => g.routes.every((r) => !r.enabled)), 'Правила выбранных списков выключаются одним запросом');
        check($('[data-action="dns-disable-selected"]').disabled && !$('[data-action="dns-enable-selected"]').disabled,
              'Кнопки включения и выключения отражают состояние правил');
        check($$('#dns-bulk .icon-btn').every((b) => !b.textContent.trim() && (b.title || b.dataset.tip)),
              'Действия панели — значки с подсказками');

        // Флажок эксклюзивности отправляется только при сохранении.
        state.groups = [group(1, 2)];
        let rule = state.groups[0].routes[0];
        rule.group = state.groups[0].name; rule.reject = false;
        renderGroups(); openRouteEdit(rule.index);
        let optionsForm = $('#route-edit-form');
        const optionsBefore = window.dnsTestRequests.filter((r) => r.url === '/api/router/dns-routes/update').length;
        optionsForm.reject.click();
        check(window.dnsTestRequests.filter((r) => r.url === '/api/router/dns-routes/update').length === optionsBefore
              && $('#modal-root').textContent.includes('после «Сохранить»'), 'Флажок эксклюзивности до сохранения не отправляется на роутер, момент применения объяснён');
        $('#modal-root [data-close]').click();
        check(!rule.reject, 'Отмена не меняет эксклюзивность правила');
        openRouteEdit(rule.index); optionsForm = $('#route-edit-form');
        optionsForm.reject.checked = true; optionsForm.requestSubmit();
        for (let n = 0; n < 20 && $('#route-edit-form'); n++) await tick();
        await tick();
        const optionsCall = window.dnsTestRequests.filter((r) => r.url === '/api/router/dns-routes/update').at(-1);
        check(optionsCall?.payload.reject === true && optionsCall.payload.expected_route.reject === false
              && state.groups[0].routes[0].reject === true, 'Сохранение отправляет эксклюзивность вместе со снимком исходного правила и обновляет флаги');
        window.dnsOptionsFail = true;
        openRouteEdit(rule.index); optionsForm = $('#route-edit-form'); optionsForm.reject.checked = false; optionsForm.requestSubmit();
        await tick(); await tick();
        check(state.groups[0].routes[0].reject === true && !!$('#route-edit-form'),
              'Ошибка сохранения не выдаёт новые флаги за применённые');
        window.dnsOptionsFail = false; $('#modal-root [data-close]').click();

        // Несколько роутеров: меню переключения и сброс данных прежнего роутера.
        state.settings = {has_password: true, active_router: 'r1', routers: [
            {id: 'r1', name: 'Дом', router_host: '192.168.1.1', has_password: true},
            {id: 'r2', name: 'Дача', router_host: '192.168.2.1', has_password: true}]};
        setConn('ok');
        check($('#conn .conn-text').textContent === 'Дом', 'Кнопка роутера показывает название активного роутера');
        $('#conn').click();
        const items = $$('.ctx .ctx-item');
        check(items.length === 4 && items[0].getAttribute('aria-checked') === 'true' && items[1].textContent.includes('Дача')
              && items[1].textContent.includes('192.168.2.1'), 'Меню показывает роутеры и отмечает активный');
        items[1].click();
        for (let n = 0; n < 10 && state.settings.active_router !== 'r2'; n++) await tick();
        await tick();
        const select = window.dnsTestRequests.find((r) => r.url === '/api/routers/select');
        check(select?.payload.id === 'r2' && select.headers['X-Router'] === 'r1', 'Переключение отправляет выбранный роутер');
        check(state.settings.active_router === 'r2' && !state.groupSelected.size && window.dnsLastHeaders['X-Router'] === 'r2',
              'После переключения выбор сброшен, данные запрашиваются у нового роутера');
        check($('#conn .conn-text').textContent === 'Дача' && !$('.ctx'), 'Меню закрыто, на кнопке новый роутер');
        $('#conn').click();
        $$('.ctx .ctx-item').at(-1).click();
        check($('#modal-root h2')?.textContent === 'Новый роутер' && $('#settings-form').name && !$('[data-delete-router]'),
              'Пункт «Добавить роутер» открывает форму нового роутера');
        $('#modal-root [data-close]').click();
        $('#conn').click();
        $$('.ctx .ctx-item').at(-2).click();
        check($('#settings-form').router_host.value === '192.168.2.1' && !!$('[data-delete-router]'), 'Настройки открываются для активного роутера');
        $('#modal-root [data-close]').click();

        box.style.width = '';
        state.dnsView = 'cards';
        state.groups = [
            {...group(1), title: 'Рабочие приложения', entries: ['example.com'], routes: [], count: 1},
            {...group(2), title: 'Тест', entries: ['a.example.com', '1.1.1.0/24'], count: 2},
        ];
        $('#dns-search').value = 'a.example.com';
        renderGroups();
        const hint = $('#dns-search-hint');
        check(hint.textContent.includes('нет активного правила') && hint.textContent.includes('активно через')
              && hint.textContent.includes('Рабочие приложения') && hint.textContent.includes('Тест'),
              'Поиск показывает все подходящие списки и статус правил');
        $('#dns-search').value = '1.1.1.9';
        renderGroups();
        check(hint.textContent.includes('1.1.1.0/24') && dnsShownGroups().length === 1,
              'Адрес внутри подсети найден в подсказке и среди карточек');
        $('#dns-search').value = '';
        renderGroups();
        $('[data-action="group-more"]').click();
        check($('.ctx')?.textContent.includes('Скачать TXT') && $('.ctx')?.textContent.includes('Удалить список'),
              'У карточки есть меню дополнительных действий с явным форматом TXT');
        closeMenu();

        const oldApi = api;
        const tests = [];
        let failPlan = false, finishPlan;
        api = async (url, method, data) => {
            tests.push({url, data});
            if (url === '/api/parse-entries') return {valid: data.text.includes('пример.рф')
                ? ['xn--e1afmkfd.xn--p1ai', '1.1.1.0/24', '1.1.1.0/25'] : ['example.org', '1.1.1.1'], invalid: []};
            if (url === '/api/router/import/preview') {
                if (failPlan) throw new Error('Проверка отклонена');
                if (data.mode === 'merge') await new Promise((resolve) => { finishPlan = resolve; });
                return {commands: 2, preview_id: data.mode, summary: {lists_removed: 1, lists_created: 1}};
            }
            if (url === '/api/router/import') return {summary: {}, backup: 'test.json'};
            if (url === '/api/generate') return {files: []};
            return oldApi(url, method, data);
        };
        const settle = () => new Promise((resolve) => setTimeout(resolve, 210));
        openGroupCreate('пример.рф 1.1.1.0/24 1.1.1.0/25');
        await settle();
        check($('#group-preview').textContent.includes('3 записи') && tests.at(-1).url === '/api/parse-entries',
              'Предпросмотр использует серверный разбор домена и двух подсетей');
        const lastButton = $('#modal-root .modal-foot .primary');
        lastButton.focus();
        lastButton.dispatchEvent(new KeyboardEvent('keydown', {key: 'Tab', bubbles: true}));
        check(document.activeElement === $('#modal-root [data-close]'), 'Фокус остаётся в диалоге');
        $('#modal-root [data-close]').click();
        await handleImportFile('mix.txt', 'example.org 1.1.1.1');
        check($('[data-dom]')?.textContent.includes('(1)') && $('[data-ip]')?.textContent.includes('(1)'),
              'Текстовый импорт предлагает обе части смешанного файла');
        $('#modal-root [data-close]').click();

        state.interfaces = [{id: 'wg', tunnel: true, description: 'VPN'}];
        openImport({format: 1, groups: [{title: 'Work', entries: ['example.com']}],
            interfaces: [{id: 'another', title: 'Remote'}], ip_routes: []}, 'example.json');
        const importForm = $('#import-form'), submitPlan = $('button[form=import-form]');
        check(submitPlan.disabled && $('select[data-src]', importForm).value === '',
              'Ожидание плана блокирует импорт, незнакомому интерфейсу не назначается первый VPN');
        await settle();
        $('input[value="replace_all"]', importForm).click();
        $('input[name="group"]', importForm).click();
        finishPlan();
        await tick();
        check(submitPlan.disabled && $('#imp-summary').textContent.includes('Выберите'), 'Поздний ответ не разблокирует пустую замену');
        failPlan = true;
        $('input[name="group"]', importForm).click();
        await settle();
        check(submitPlan.disabled && $('#imp-summary').textContent.includes('Проверка отклонена'),
              'При ошибке предпросмотра замена недоступна');
        failPlan = false;
        importForm.dispatchEvent(new Event('change', {bubbles: true}));
        await settle();
        check(!submitPlan.disabled && $('#imp-summary').textContent.includes('Будет удалено'), 'Работает только актуальный расчёт удаления');
        submitPlan.click();
        await tick();
        const dialog = $('#modal-root').lastElementChild;
        check(dialog.textContent.includes('Дача') && dialog.textContent.includes('Будет удалено')
              && !tests.some((r) => r.url === '/api/router/import'), 'Перед заменой видны роутер и число удалений, записи ещё нет');
        $('[data-ok]', dialog).click();
        await tick();
        check(tests.find((r) => r.url === '/api/router/import')?.data.preview_id === 'replace_all',
              'Применяется именно подтверждённый план');
        $('#modal-root [data-close]').click();

        state.sitesSelected.clear();
        $('#merge-all').checked = false;
        await downloadBats();
        check(!tests.at(-1).data.merge_all && !tests.at(-1).data.site_ids.length, 'Все сайты без объединения получают отдельные BAT');
        $('#merge-all').checked = true;
        await downloadBats();
        check(tests.at(-1).data.merge_all, 'Объединение BAT включается переключателем');
        await downloadBats(17);
        check(!tests.at(-1).data.merge_all && tests.at(-1).data.site_ids[0] === 17, 'Кнопка в строке формирует BAT по ID страницы');
        api = oldApi;
        const params = new URLSearchParams(location.search);
        if (params.has('preview')) {
            state.groups = [group(1, 10), group(2, 14), group(3, 10)];
            state.groups[0].title = 'Рабочие приложения';
            state.groups[1].title = 'Видео и музыка';
            state.groups[2].title = 'Без меток правила';
            state.groups[2].routes = [route(3, false, false)];
            box.style.width = '';
            renderGroups();
            $('#toasts').innerHTML = '';
            document.documentElement.dataset.theme = params.get('theme') || 'dark';
            window.scrollTo(0, 0);
        }
    } catch (error) {
        failures++;
        report.push(`ERROR ${error.stack}`);
    }
    document.body.dataset.testStatus = failures ? 'failed' : 'passed';
    document.body.dataset.testCount = String(report.length);
    const output = document.createElement('pre');
    output.id = 'test-report';
    output.textContent = report.join('\n');
    if (new URLSearchParams(location.search).has('preview')) output.hidden = true;
    document.body.append(output);
});
