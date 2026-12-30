els => {
                const root = document.querySelector('#announcementList') ||
                    document.querySelector('#announcementForm');
                if (!root) return null;
                const rows = els.filter(li => !li.matches('.noItems'));
                const empty = [...root.querySelectorAll(':scope > .noItems')].some(visibleHint);
                const pending = initial || root.closest('[aria-busy=true]') || root.querySelector('[aria-busy=true]') ||
                    !!rows.length === empty ||
                    rows.some((li, i) =>
                        !li.querySelector('h3') || !li.querySelector('.details .vtbegenerated') ||
                        (li.hasAttribute('aria-setsize') && Number(li.getAttribute('aria-setsize')) !== rows.length) ||
                        (li.hasAttribute('aria-posinset') && Number(li.getAttribute('aria-posinset')) !== i + 1)
                    );
                const toMarkdown = root => {
                    const render = node => {
                        if (!node) return '';
                        if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
                        if (node.nodeType !== Node.ELEMENT_NODE) return '';
                        const tag = node.tagName.toLowerCase();
                        const content = Array.from(node.childNodes).map(render).join('');
                        if (tag === 'br') return '\n';
                        if (tag === 'p') return content.trim() + '\n\n';
                        if (tag === 'a') {
                            const label = content.trim();
                            return node.href
                                ? '[' + (label || node.href) + '](' + node.href + ')'
                                : label;
                        }
                        if (tag === 'img') {
                            const alt = (node.getAttribute('alt') || '公告图片').trim();
                            return node.src ? '![' + alt + '](' + node.src + ')' : '';
                        }
                        if (tag === 'strong' || tag === 'b') return '**' + content.trim() + '**';
                        if (tag === 'em' || tag === 'i') return '*' + content.trim() + '*';
                        if (tag === 'code') return '`' + content.trim() + '`';
                        if (tag === 'ul' || tag === 'ol') {
                            const ordered = tag === 'ol';
                            const start = Number.parseInt(node.getAttribute('start') || '1', 10) || 1;
                            let index = 0;
                            return Array.from(node.children)
                                .filter(child => child.tagName && child.tagName.toLowerCase() === 'li')
                                .map(li => {
                                    const prefix = ordered ? (start + index++) + '. ' : '- ';
                                    const item = render(li).trim().replace(
                                        /\n/g, '\n' + ' '.repeat(prefix.length)
                                    );
                                    return prefix + item + '\n';
                                }).join('') + '\n';
                        }
                        if (tag === 'li') return content.trim() + '\n';
                        if (tag === 'hr') return '\n---\n\n';
                        return content;
                    };
                    return render(root)
                        .replace(/[ \t]+\n/g, '\n')
                        .replace(/\n{3,}/g, '\n\n')
                        .trim();
                };
                const entries = rows.map(li => {
                    const details = li.querySelector('.details');
                    const body = details?.querySelector('.vtbegenerated');
                    const info = li.querySelector('.announcementInfo');
                    const infoLines = Array.from(info?.querySelectorAll('p') || [])
                        .map(p => (p.innerText || '').trim()).filter(Boolean);
                    const postedToLine = infoLines.find(
                        line => line.toLowerCase().startsWith('posted to:')
                    ) || '';
                    const postedTo = postedToLine.includes(':')
                        ? postedToLine.slice(postedToLine.indexOf(':') + 1).trim()
                        : '';
                    return {
                        title: (li.querySelector('h3.item, h3')?.innerText || '').trim(),
                        posted_on: (details?.querySelector('p')?.innerText || '').trim(),
                        body_markdown: body ? toMarkdown(body) : '',
                        posted_by: infoLines.join('\n'),
                        posted_to: postedTo,
                    };
                });
                if (!pending) return entries;
                // 加载占位、空态和模板行不能当作已见公告。
                let expected = 0;
                const known = entries.filter((entry, i) => {
                    if (!entry.posted_to || !(entry.title || entry.body_markdown)) return false;
                    expected = Math.max(expected, Number(rows[i].getAttribute('aria-setsize')) || 0,
                        Number(rows[i].getAttribute('aria-posinset')) || 0);
                    return true;
                });
                return {entries: known, expected};
            }