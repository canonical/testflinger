/**
 * "Report as Broken" form validation.
 *
 * Rejects whitespace-only descriptions and disables the submit button once
 * the form is submitted to prevent duplicate reports.
 */

/**
  Attach validation handlers to the "Report as Broken" form, if present
*/
function initBrokenForm() {
  const form = document.getElementById('broken-form');
  const text = document.getElementById('broken-description');
  if (!form || !text) {
    return;
  }
  text.addEventListener('input', function() {
    text.setCustomValidity('');
  });
  form.addEventListener('submit', function(event) {
    if (!text.value.trim()) {
      event.preventDefault();
      text.setCustomValidity('Please describe the issue.');
      text.reportValidity();
      return;
    }
    form.querySelector('[type=submit]').disabled = true;
  });
}

if (typeof document !== 'undefined') {
  document.addEventListener('DOMContentLoaded', initBrokenForm);
}
