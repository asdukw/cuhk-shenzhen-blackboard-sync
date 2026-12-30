roots => roots.map(root => {
        // 按组遍历。只遍历计数标记会跳过尚无标记、也没有叶子行的整个折叠组。
        const groups = [...root.querySelectorAll('ul.blockGroups > li')].filter(group =>
            group.matches('.blockGroup') ||
            group.querySelector('.newItemCount, [aria-expanded], [aria-controls], ul, .due'));
        const group_ids = [];
        const counts = groups.map(group => {
            const found = group.querySelectorAll('.due').length;
            const markers = group.querySelectorAll('.newItemCount');
            const numbers = markers[0]?.textContent.match(/\d+/g);
            const control = group.querySelector('[aria-expanded][aria-controls]');
            group_ids.push(control?.getAttribute('aria-controls') || group.querySelector('ul')?.id || '');
            const labels = [control?.getAttribute('aria-label'), control?.textContent];
            let expected = null;
            if (markers.length === 1 && numbers?.length === 1) {
                expected = Number(numbers[0]);
            } else if (!markers.length) {
                // 隐藏行也能直接读取。无标记的空面板只有可见的组内空提示才可确认。
                if (found || [...group.querySelectorAll('.noItems')].some(visibleHint))
                    expected = found;
            }
            // 标题可暴露行数缺口，但不能单凭标题确认空组或授权点击。
            for (const label of labels) {
                const hint = label?.match(/\((\d+)\)\s*$/);
                if (hint && Number(hint[1]) !== expected) expected = null;
            }
            return [expected, found];
        });
        if ([...root.querySelectorAll('.newItemCount')].some(n => !n.closest('ul.blockGroups > li')))
            counts.push([null, 0]);
        return {
            id: root.id,
            // 两个分区都只显示空提示时再观察一小段时间，避免把刚出现的空壳写成零任务。
            busy: initial || (!document.querySelector('#pastDueView .due, #dueView .due') &&
                performance.now() - (nav?.domContentLoadedEventStart || 0) < 3200) ||
                !!(root.closest('[aria-busy=true]') || root.querySelector('[aria-busy=true]')),
            collapsed: !!root.querySelector('button[aria-expanded=false][aria-controls]'),
            // 零项分组有自己的空提示，不能据此判定整个分区为空。
            empty: [...root.querySelectorAll('.noItems')].some(node => {
                if (!visibleHint(node)) return false;
                const group = node.closest('ul.blockGroups > li');
                return !groups.includes(group) || !!group.querySelector('.due');
            }),
            counts,
            group_ids,
            dates: root.querySelectorAll('.due').length,
            entries: [...root.querySelectorAll('li')]
                .filter(e => e.querySelector('.due') && !e.querySelector('li'))
                .map(e => {
                    const text = node => (node?.innerText || node?.textContent || '').trim();
                    return {
                        title: text(e.querySelector('a:not(.cmimg)')),
                        due_text: text(e.querySelector('.due')),
                    };
                }),
        };
    })