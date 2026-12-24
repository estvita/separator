// Declarative handlers instead of inline on* attributes, which a nonce-based CSP blocks.
//   data-confirm="Text"  on a form (submit) or a button/link (click): asks first, cancels on "No"
//   data-navigate        on a select: opens the URL in the selected option's value
//   data-autosubmit      on a select: submits its form on change
//   data-select-on-click on an input: selects its text on click
//   data-reload          on a button: reloads the page
// Capture phase: the confirmation runs before the element's own listeners (.connect-btn) and stops them.
document.addEventListener('click', event => {
    const confirmed = event.target.closest('[data-confirm]:not(form)');
    if (confirmed && !window.confirm(confirmed.dataset.confirm)) {
        event.preventDefault();
        event.stopImmediatePropagation();
        return;
    }
    const input = event.target.closest('[data-select-on-click]');
    if (input) {
        input.select();
    }
    if (event.target.closest('[data-reload]')) {
        window.location.reload();
    }
}, true);

document.addEventListener('submit', event => {
    const form = event.target;
    if (form.matches('[data-confirm]') && !window.confirm(form.dataset.confirm)) {
        event.preventDefault();
        event.stopImmediatePropagation();
    }
}, true);

document.addEventListener('change', event => {
    const select = event.target;
    if (select.matches('select[data-navigate]') && select.value) {
        window.location.href = select.value;
    } else if (select.matches('select[data-autosubmit]') && select.form) {
        select.form.submit();
    }
});

// reCAPTCHA (django_recaptcha widget): its template renders no script, see templates/django_recaptcha/includes.
// api.js renders every .g-recaptcha when it loads. The page is parsed already: this file is loaded with defer.
if (document.querySelector('.g-recaptcha') && !document.getElementById('recaptcha-api')) {
    const api = document.createElement('script');
    api.id = 'recaptcha-api';
    api.src = 'https://www.google.com/recaptcha/api.js';
    api.async = true;
    document.head.append(api);
}

document.addEventListener('DOMContentLoaded', () => {
document.querySelectorAll('table').forEach(table => {
    if (table.closest('.table-responsive, .table-scroll')) {
    return;
    }

    const wrapper = document.createElement('div');
    wrapper.className = 'table-scroll';
    table.parentNode.insertBefore(wrapper, table);
    wrapper.appendChild(table);
});

document.querySelectorAll('.connect-btn').forEach(btn => {
    btn.addEventListener('click', function(e){
    btn.textContent = 'Wait...';
    btn.classList.add('disabled');
    btn.setAttribute('aria-disabled', 'true');
    btn.onclick = function(){ return false; };
    });
});

document.querySelectorAll('.subpages-block-container').forEach(container => {
    const list = container.querySelector('.subpages-block');
    const buttons = container.querySelectorAll('.subpages-block__sort');
    let activeField = null;
    let direction = 'desc';

    Array.from(list.children).forEach((item, index) => {
        item.dataset.originalOrder = index;
    });

    const buildTree = () => {
        const roots = [];
        const stack = [];

        Array.from(list.children).forEach(item => {
            const level = Number(item.dataset.level);
            const node = {item, children: []};

            stack.length = level;
            if (level > 0 && stack[level - 1]) {
                stack[level - 1].children.push(node);
            } else {
                roots.push(node);
            }
            stack[level] = node;
        });

        return roots;
    };

    const sortNodes = (nodes, field) => {
        nodes.sort((left, right) => {
            const leftDate = left.item.dataset[field] || '';
            const rightDate = right.item.dataset[field] || '';
            const dateOrder = leftDate.localeCompare(rightDate);

            if (dateOrder !== 0) {
                return direction === 'asc' ? dateOrder : -dateOrder;
            }
            return Number(left.item.dataset.originalOrder) - Number(right.item.dataset.originalOrder);
        });
        nodes.forEach(node => sortNodes(node.children, field));
    };

    const appendNodes = (nodes, fragment) => {
        nodes.forEach(node => {
            fragment.appendChild(node.item);
            appendNodes(node.children, fragment);
        });
    };

    buttons.forEach(button => {
        button.addEventListener('click', () => {
            const field = button.dataset.sortField;
            direction = activeField === field && direction === 'desc' ? 'asc' : 'desc';
            activeField = field;

            const tree = buildTree();
            sortNodes(tree, field);
            const fragment = document.createDocumentFragment();
            appendNodes(tree, fragment);
            list.appendChild(fragment);

            buttons.forEach(currentButton => {
                const indicator = currentButton.querySelector('.subpages-block__sort-indicator');
                indicator.textContent = currentButton === button
                    ? (direction === 'asc' ? '↑' : '↓')
                    : '↕';
            });
        });
    });
});
});
