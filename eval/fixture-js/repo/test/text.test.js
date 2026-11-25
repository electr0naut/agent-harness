import { describe, expect, test } from "vitest";
import { capitalize } from "../src/text.js";

describe("capitalize", () => {
  test("uppercases the first letter", () => {
    expect(capitalize("word")).toBe("Word");
  });
  test("keeps the empty string", () => {
    expect(capitalize("")).toBe("");
  });
});
