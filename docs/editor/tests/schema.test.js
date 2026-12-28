import assert from 'node:assert/strict';
import test from 'node:test';
import { createDefaultConfig, createPackage, validateConfig } from '../src/schema.js';

test('malformed method names and repository selections yield diagnostics, not exceptions', () => {
  const config = createDefaultConfig();
  config.packages.sample = createPackage('sample', 'apt-mirror2');
  config.packages.sample.settings.options.config = [{ src: 'https://example.org', dst: 'repo', check_gpg: false, dist: [null, 1, {}] }];
  assert.ok(validateConfig(config).some((issue) => issue.severity === 'error'));
  config.packages.sample.synctype = { toString: 1 };
  assert.ok(validateConfig(config).some((issue) => issue.severity === 'error'));
});

test('methods with required options reject a missing options object', () => {
  for (const method of ['jigdo', 'apt-mirror2']) {
    const config = createDefaultConfig();
    config.packages.sample = createPackage('sample', method);
    delete config.packages.sample.settings.options;

    assert.ok(validateConfig(config).some((issue) => (
      issue.severity === 'error'
      && issue.message === 'Required value is missing.'
      && issue.path.join('.') === 'packages.sample.settings.options'
    )), `${method} should require settings.options`);
  }
});

test('methods without required options allow a missing options object', () => {
  const config = createDefaultConfig();
  config.packages.sample = createPackage('sample', 'rsync');
  delete config.packages.sample.settings.options;

  assert.equal(validateConfig(config).some((issue) => (
    issue.severity === 'error'
    && issue.path.join('.') === 'packages.sample.settings.options'
  )), false);
});

test('local packages require a destination directory', () => {
  const config = createDefaultConfig();
  config.packages.sample = createPackage('sample', 'local');
  config.packages.sample.settings.dst = '';
  assert.ok(validateConfig(config).some((issue) => (
    issue.severity === 'error' && issue.path.join('.') === 'packages.sample.settings.dst'
  )));
});

test('an empty package map is valid but a missing one is not', () => {
  const config = createDefaultConfig();
  assert.deepEqual(validateConfig(config), []);
  delete config.packages;
  assert.ok(validateConfig(config).some((issue) => issue.path[0] === 'packages' && issue.severity === 'error'));
});

test('blank package IDs cannot select every worker job', () => {
  for (const id of ['', '  ']) {
    const config = createDefaultConfig();
    config.packages[id] = createPackage(id);
    assert.ok(validateConfig(config).some((issue) => issue.message === 'Package ID cannot be empty.'));
  }
});

test('package IDs cannot overwrite web status fields', () => {
  for (const id of ['lists', 'mirrorname', 'lastupdate']) {
    const config = createDefaultConfig();
    config.packages[id] = createPackage(id);
    assert.ok(validateConfig(config).some((issue) => issue.path.join('.') === 'packages.' + id && issue.severity === 'error'));
  }
});

test('rsync-based methods require both paths before export', () => {
  for (const method of ['rsync', 'ubuntu', 'jigdo']) {
    const config = createDefaultConfig();
    config.packages.sample = createPackage('sample', method);
    config.packages.sample.settings.dst = '   ';
    const errors = validateConfig(config).filter((issue) => issue.severity === 'error');
    for (const key of ['src', 'dst']) {
      assert.ok(errors.some((issue) => issue.path.join('.') === 'packages.sample.settings.' + key));
    }
  }
});
