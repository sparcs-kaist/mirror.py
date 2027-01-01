import npm from "./npm.js";

const definitions = [npm];

export const syncMethods = Object.freeze(Object.fromEntries(
  definitions.map((definition) => [definition.name, Object.freeze(definition)]),
));

function getDefinition(method) {
  if (typeof method !== "string" || !Object.hasOwn(syncMethods, method)) return undefined;
  return syncMethods[method];
}

export function configureSyncPackage(packageValue) {
  getDefinition(packageValue.synctype)?.configurePackage?.(packageValue);
  return packageValue;
}

export function transitionSyncPackage(previous, next, state) {
  const source = getDefinition(previous.synctype);
  const target = getDefinition(next.synctype);
  if (target?.enterTransition) {
    const methodState = state[next.synctype] ??= {};
    target.enterTransition(previous, next, methodState);
  } else {
    source?.leaveTransition?.(previous, state[previous.synctype] ?? {});
    next.settings = {
      ...previous.settings,
      options: { ...next.settings.options, ...previous.settings.options },
    };
  }
  return next;
}

export function validateSyncPackage(method, packageValue, packagePath, configValue, issues, helpers) {
  getDefinition(method)?.validate?.(packageValue, packagePath, configValue, issues, helpers);
}
