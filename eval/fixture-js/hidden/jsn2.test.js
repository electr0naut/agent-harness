import { describe, expect, test } from "vitest";
import { chunk } from "../src/chunk.js";

describe("JSN-2 chunk", () => {
  test("even split", () => {
    expect(chunk([1, 2, 3, 4], 2)).toEqual([[1, 2], [3, 4]]);
  });
  test("short last chunk", () => {
    expect(chunk([1, 2, 3], 2)).toEqual([[1, 2], [3]]);
  });
  test("empty input", () => {
    expect(chunk([], 3)).toEqual([]);
  });
  test("bad size", () => {
    expect(() => chunk([1], 0)).toThrow(RangeError);
    expect(() => chunk([1], 1.5)).toThrow(RangeError);
  });
  test("does not modify the input", () => {
    const a = [1, 2, 3];
    chunk(a, 2);
    expect(a).toEqual([1, 2, 3]);
  });
});
