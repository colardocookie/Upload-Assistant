const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../scripts/animez-form-inspector.js"), "utf8");

function inspect(forms) {
  const output = [];
  vm.runInNewContext(script, {
    URL,
    document: { forms },
    location: { href: "https://animez.to/upload" },
    console: { log: value => output.push(value) }
  });
  assert.equal(output.length, 1);
  return JSON.parse(output[0]);
}

function field(name, type, value, other = {}) {
  return { name, type, value, matches: selector => selector === ":disabled" && Boolean(other.disabled), ...other };
}

test("reads native selections and Tom Select choices from an upload form", () => {
  const [form] = inspect([
    {
      action: "https://animez.to/torrents",
      method: "post",
      elements: [
        field("torrent", "file", "private.torrent"),
        field("collection_type", "select-one", "", {
          tomselect: {
            settings: { valueField: "id", labelField: "name" },
            options: { single: { id: "single", name: "Single" }, batch: { id: "batch", name: "Batch" } },
            getValue: () => "batch"
          }
        }),
        field("languages[]", "select-multiple", "80", {
          options: [{ value: "80", label: "Japanese" }, { value: "45", label: "English" }],
          selectedOptions: [{ value: "80" }, { value: "45" }]
        }),
        field("is_anonymous", "checkbox", "1", { checked: false }),
        field("is_draft", "hidden", "0", { disabled: true })
      ]
    }
  ]);

  assert.equal(form.action, "/torrents");
  assert.equal(form.method, "POST");
  assert.deepEqual(form.fields[1], {
    name: "collection_type",
    type: "select-one",
    disabled: false,
    selected: "batch",
    choices: [{ label: "Single", value: "single" }, { label: "Batch", value: "batch" }]
  });
  assert.deepEqual(form.fields[2].selected, ["80", "45"]);
  assert.equal(form.fields[3].selected, null);
  assert.equal(form.fields[4].disabled, true);
});

test("keeps only the names and types of sensitive or unrelated fields", () => {
  const [form] = inspect([
    {
      action: "https://animez.to/torrents/73?private=private-query#private-fragment",
      method: "post",
      elements: [
        field("_token", "hidden", "private-csrf"),
        field("announce_url", "url", "private-announce"),
        field("name", "text", "private-release-name"),
        field("torrent_file", "file", "private-filename"),
        field("episode", "password", "private-password")
      ]
    }
  ]);

  assert.equal(form.action, "/torrents/73");
  assert.deepEqual(form.fields, [
    { name: "_token", type: "hidden" },
    { name: "announce_url", type: "url" },
    { name: "name", type: "text" },
    { name: "torrent_file", type: "file" },
    { name: "episode", type: "password" }
  ]);
});

test("ignores an unrelated form", () => {
  assert.deepEqual(inspect([{ elements: [field("search", "search", "query"), field("resolution", "select-one", "1080p")] }]), []);
});

test("finds editor-only aliases even before JS populates choices", () => {
  const [form] = inspect([{
    action: "/torrents/73", method: "post", elements: [
      field("audio_language_ids[]", "select-multiple", "", { selectedOptions: [] }),
      field("subtitle_language_ids", "select-one", ""),
      field("screenshot_ids[]", "hidden", "private-id"),
    ]
  }]);
  assert.deepEqual(form.fields.map(f => f.name), ["audio_language_ids[]", "subtitle_language_ids", "screenshot_ids[]"]);
  assert.deepEqual(form.fields[0].selected, []);
  assert.equal(JSON.stringify(form).includes("private-id"), false);
});
