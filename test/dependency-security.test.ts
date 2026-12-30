import { createRequire } from 'node:module';
import { describe, expect, it } from 'vitest';

const require = createRequire(import.meta.url);
const parser = '@typescript-eslint/typescript-estree';
const globConsumers = ['eslint', '@eslint/config-array', parser];
const { gte } = createRequire(require.resolve(parser))('semver') as { gte(version: string, minimum: string): boolean };

describe('development dependency security', () => {
  // Check the copies resolved by the tools, including any nested installs.
  it.each([
    ...globConsumers.map(consumer => ({ consumer, name: 'minimatch', minimum: '11.0.25' })),
    { consumer: parser, name: 'semver', minimum: '7.8.6' }
  ])('$consumer resolves $name at or above $minimum', ({ consumer, name, minimum }) => {
    const fromTool = createRequire(require.resolve(consumer));
    const { version } = fromTool(`${name}/package.json`) as { version: string };
    expect(gte(version, minimum), `${name}@${version}`).toBe(true);
  });

  it.each(globConsumers)(
    'rejects oversized glob preprocessing through %s', dependency => {
      const dependencyRequire = createRequire(require.resolve(dependency));
      const { Minimatch } = dependencyRequire('minimatch') as typeof import('minimatch');
      const pattern = Array(8).fill('**/../segment/leaf').join('/');
      expect(() => new Minimatch(pattern, { optimizationLevel: 2, braceExpandMax: 16 })).toThrow(RangeError);
      expect(new Minimatch('**/segment/leaf', { optimizationLevel: 2 }).match('example/segment/leaf')).toBe(true);
    }
  );
});
