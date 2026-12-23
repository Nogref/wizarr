/*
 * Settings > Authentik, the Plex Members list (fork): "Select all" and the
 * filter act on the shown rows, and the button counts the selected members.
 * The listeners are on the document, because htmx loads the page later.
 */
const formOf = (element) => element.closest?.('[data-member-picker]');

function update(form) {
    const count = form.querySelectorAll('input[name="member_ids"]:checked').length;
    form.querySelector('[data-selected-count]').textContent = count;
    form.querySelector('[data-submit]').disabled = count === 0;
}

document.addEventListener('change', (event) => {
    const form = formOf(event.target);
    if (!form) return;
    if (event.target.matches('[data-select-all]')) {
        form.querySelectorAll('[data-name]:not([hidden]) input[name="member_ids"]').forEach((box) => {
            box.checked = event.target.checked;
        });
    }
    update(form);
});

document.addEventListener('input', (event) => {
    if (!event.target.matches('[data-member-filter]')) return;
    const query = event.target.value.trim().toLowerCase();
    formOf(event.target).querySelectorAll('[data-name]').forEach((row) => {
        row.hidden = query !== '' && !row.dataset.name.includes(query);
    });
});

document.addEventListener('keydown', (event) => {
    // Enter in the filter must not send the form.
    if (event.key === 'Enter' && event.target.matches?.('[data-member-filter]')) event.preventDefault();
});
