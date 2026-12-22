import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const css = readFileSync(new URL("../app/globals.css", import.meta.url), "utf8");

function token(name) {
  const match = css.match(new RegExp(`--${name}: (#[0-9a-f]{6});`, "i"));
  assert.ok(match, `Missing ${name}`);
  return match[1];
}

function luminance(hex) {
  const channels = hex.slice(1).match(/../g).map((value) => {
    const srgb = Number.parseInt(value, 16) / 255;
    return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
}

function contrast(first, second) {
  const [dark, light] = [luminance(first), luminance(second)].sort((a, b) => a - b);
  return (light + 0.05) / (dark + 0.05);
}

test("workspace text and state colors meet AA contrast targets", () => {
  const normal = token("text");
  const muted = token("text-muted");
  for (const bg of [token("bg"), token("bg-card"), token("bg-input"), "#151821"]) {
    for (const fg of [normal, muted, token("accent")]) {
      assert.ok(contrast(fg, bg) >= 4.5, `${fg} on ${bg}`);
    }
    assert.ok(contrast("#b6c5ff", bg) >= 3, `focus outline on ${bg}`);
  }
  for (const bg of [token("accent"), token("accent-hov"), "#c6d0ff"]) {
    assert.ok(contrast("#141b32", bg) >= 4.5);
  }
  for (const bg of ["#252c3c", "#323b52"]) assert.ok(contrast(normal, bg) >= 4.5);
  assert.ok(contrast(muted, "#222632") >= 4.5);
  assert.ok(contrast(token("danger"), "#302128") >= 4.5);
});
