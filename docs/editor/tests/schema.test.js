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

test('npm packages use safe disabled defaults', () => {
  const packageValue = createPackage('npm', 'npm');
  assert.equal(packageValue.disabled, true);
  assert.equal(packageValue.syncrate, 'PT1H');
  assert.equal(packageValue.settings.src, 'https://registry.npmjs.org');
  assert.deepEqual(packageValue.settings.options, { concurrency: 16, scan_interval: 'P7D' });

  const config = createDefaultConfig();
  config.packages.npm = packageValue;
  assert.deepEqual(validateConfig(config), []);
});

test('npm packages reject unsafe public and storage settings', () => {
  const cases = [
    [['hostname'], 'https://mirror.example.org'],
    [['hostname'], 'mirror.example.org:443'],
    [['packages', 'npm', 'href'], 'npm'],
    [['packages', 'npm', 'href'], '/npm/../private'],
    [['packages', 'npm', 'settings', 'src'], 'https://registry.npmjs.org/path'],
    [['packages', 'npm', 'settings', 'dst'], '/srv/mirror/../npm'],
    [['packages', 'npm', 'settings', 'options', 'concurrency'], 65],
    [['packages', 'npm', 'settings', 'options', 'scan_interval'], 'PT0S'],
    [['packages', 'npm', 'settings', 'options', 'scan_interval'], 'P999999999999999D'],
  ];
  for (const [path, value] of cases) {
    const config = createDefaultConfig();
    config.packages.npm = createPackage('npm', 'npm');
    let target = config;
    for (const part of path.slice(0, -1)) target = target[part];
    target[path.at(-1)] = value;
    assert.ok(validateConfig(config).some((issue) => (
      issue.severity === 'error' && issue.path.join('.') === path.join('.')
    )), path.join('.'));
  }
});

test('an empty package map is valid but a missing one is not', () => {
  const config = createDefaultConfig();
  assert.deepEqual(validateConfig(config), []);
  delete config.packages;
  assert.ok(validateConfig(config).some((issue) => issue.path[0] === 'packages' && issue.severity === 'error'));
});

test('runtime-invalid logger levels, formats, and filenames are rejected', () => {
  const cases = [
    [['level'], 'VERBOSE'],
    [['packagelevel'], 'VERBOSE'],
    [['format'], 'plain text'],
    [['format'], '%(message)d'],
    [['format'], '%(created)x'],
    [['format'], '%(thread)c'],
    [['packageformat'], 'plain text'],
    [['fileformat', 'filename'], ''],
    [['packagefileformat', 'filename'], ''],
    [['packageformat'], '{unknown} %(message)s'],
    [['fileformat', 'base'], ''],
    [['fileformat', 'filename'], '{packageid}'],
    [['fileformat', 'folder'], '{unknown}'],
    [['fileformat', 'filename'], '{year:04d}.log'],
    [['fileformat', 'filename'], '{packageid:s}'],
    [['fileformat', 'filename'], '{packageid!s}'],
    [['fileformat', 'filename'], '{year:.0}'],
    [['packagefileformat', 'filename'], '{package}.log'],
  ];

  for (const [path, value] of cases) {
    const config = createDefaultConfig();
    let target = config.settings.logger;
    for (const part of path.slice(0, -1)) target = target[part];
    target[path.at(-1)] = value;

    assert.ok(validateConfig(config).some((issue) => (
      issue.severity === 'error'
      && issue.path.join('.') === ['settings', 'logger', ...path].join('.')
    )), path.join('.'));
  }
});

test('Python-valid logger aliases and formats remain accepted', () => {
  const config = createDefaultConfig();
  config.settings.logger.level = 'FATAL';
  config.settings.logger.packagelevel = 'WARN';
  config.settings.logger.format = '';
  config.settings.logger.packageformat = '{{literal}} [{package!r:>10}] %%(escaped)s %(levelname)-8s %(message)r';

  assert.deepEqual(validateConfig(config), []);
  for (const format of ['%(created).2f %(levelno)04x %(message)s', '%(levelno)04X %(created).2F %(msecs)E %(relativeCreated)G', '%%(message)s']) {
    config.settings.logger.format = format;
    assert.deepEqual(validateConfig(config), []);
  }
});

test('log filenames use the correct package ID and field index bounds', () => {
  const config = createDefaultConfig();
  config.settings.logger.fileformat.filename = '{year[0]}.log';
  config.settings.logger.packagefileformat.filename = '{packageid[0]}.log';

  assert.deepEqual(validateConfig(config), []);
  config.settings.logger.fileformat.filename = '{packageid[0]}.log';
  assert.ok(validateConfig(config).some((issue) => (
    issue.path.join('.') === 'settings.logger.fileformat.filename' && issue.severity === 'error'
  )));
});

test('taskName log field warns about older Python runtimes', () => {
  const config = createDefaultConfig();
  config.settings.logger.format = '%(taskName)s %(message)s';
  const issues = validateConfig(config);
  assert.equal(issues.length, 1);
  assert.equal(issues[0].severity, 'warning');
  assert.match(issues[0].message, /Python 3.12/);
});

test('runtime state output paths must be lexically distinct', () => {
  for (const [statfile, statusfile] of [
    ['/tmp/state.json', '/tmp/state.json'],
    ['/tmp/state.json', '/tmp//./archive/../state.json'],
    ['state/stat.json', 'state/./archive/../stat.json'],
  ]) {
    const config = createDefaultConfig();
    config.settings.statfile = statfile;
    config.settings.statusfile = statusfile;

    assert.ok(validateConfig(config).some((issue) => (
      issue.severity === 'error'
      && issue.path.join('.') === 'settings.statusfile'
      && issue.message.includes('distinct')
    )));
  }

  const config = createDefaultConfig();
  config.settings.statfile = '/tmp/state.json';
  config.settings.statusfile = 'tmp/state.json';
  assert.equal(validateConfig(config).some((issue) => (
    issue.path.join('.') === 'settings.statusfile'
  )), false);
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
