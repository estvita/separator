/* Actions of an opened Bitrix24 placement (separator/bitrix/placement_session.py, docs/placements.md).
   The page renders {{ placement_token|json_script:"placement-token" }} before this script. */
window.Placement = (function () {
    'use strict';

    const node = document.getElementById('placement-token');
    const token = node ? JSON.parse(node.textContent) : '';

    // Posts an action's FormData with the token to the page's own URL; resolves to the JSON answer.
    function post(payload) {
        payload.append('placement_token', token);
        return fetch(window.location.pathname + window.location.search, {
            method: 'POST',
            body: payload,
            credentials: 'same-origin'
        }).then(function (response) { return response.json(); });
    }

    // Polls the job URL of an action's answer once a second, 60 times at most;
    // resolves to {state: 'ok'}, {state: 'error', error: ...} or {state: 'pending'} when time is out.
    function wait(url) {
        return new Promise(function (resolve) {
            function poll(attemptsLeft) {
                setTimeout(function () {
                    fetch(url, { credentials: 'same-origin', cache: 'no-store' })
                        .then(function (response) { return response.json(); })
                        .catch(function () { return { state: 'pending' }; })
                        .then(function (status) {
                            if (status.state !== 'pending' || attemptsLeft <= 1) {
                                resolve(status);
                                return;
                            }
                            poll(attemptsLeft - 1);
                        });
                }, 1000);
            }
            poll(60);
        });
    }

    return { post: post, wait: wait };
})();
