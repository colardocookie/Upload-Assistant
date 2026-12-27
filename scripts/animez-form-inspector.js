// Paste into DevTools on the AnimeZ upload form or an existing draft.
(() => {
  const allowed = new Set([
    'format', 'resolution', 'rip_type', 'collection_type',
    'languages', 'audio_languages', 'audio_language_ids',
    'subtitles', 'subtitle_languages', 'subtitle_language_ids',
    'episode', 'episode_start', 'episode_end',
    'is_anonymous', 'is_adult', 'is_censored', 'is_draft', '_method'
  ]);
  const key = name => name.replace(/\[\]$/, '').toLowerCase();

  const forms = [...document.forms].flatMap(form => {
    const fields = [...form.elements].filter(field => field.name);
    const isUploadForm = fields.some(field =>
      ['anime_id', 'rip_type', 'collection_type', 'audio_language_ids', 'subtitle_language_ids', 'is_draft'].includes(key(field.name)) ||
      (field.type === 'file' && ['torrent', 'torrent_file'].includes(key(field.name)))
    );
    if (!isUploadForm) return [];

    return [{
      action: new URL(form.action || location.href, location.href).pathname,
      method: form.method.toUpperCase(),
      fields: fields.map(field => {
        const entry = { name: field.name, type: field.type };
        if (!allowed.has(key(field.name)) || ['file', 'password'].includes(field.type)) {
          return entry;
        }

        const control = field.tomselect;
        const choices = new Map();
        for (const option of field.options ?? []) {
          choices.set(option.value, option.label);
        }
        if (control) {
          const { valueField, labelField } = control.settings;
          for (const option of Object.values(control.options ?? {})) {
            const value = option[valueField];
            if (value != null) {
              choices.set(String(value), String(option[labelField] ?? value));
            }
          }
        }

        entry.disabled = field.matches(':disabled');
        if (control) {
          entry.selected = control.getValue();
        } else if (field.type === 'select-multiple') {
          entry.selected = [...field.selectedOptions].map(option => option.value);
        } else if (['checkbox', 'radio'].includes(field.type) && !field.checked) {
          entry.selected = null;
        } else {
          entry.selected = field.value;
        }

        if (choices.size) {
          entry.choices = [...choices].map(([value, label]) => ({ label, value }));
        }
        return entry;
      })
    }];
  });

  console.log(JSON.stringify(forms, null, 2));
})();
