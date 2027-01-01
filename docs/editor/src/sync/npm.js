const schema = {
  title: "npm options",
  type: "object",
  properties: {
    concurrency: {
      type: "integer",
      minimum: 1,
      maximum: 64,
      default: 16,
      description: "Maximum concurrent metadata and tarball requests.",
    },
    scan_interval: {
      type: "string",
      default: "P7D",
      description: "Positive ISO 8601 target duration for one rolling full scan.",
    },
  },
  required: [],
  additionalProperties: false,
  "x-group": "Method options",
};

function validPositiveDuration(value) {
  if (typeof value !== "string") return false;
  const match = /^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$/.exec(value);
  if (match === null || !match.slice(1).some(Boolean)) return false;
  if (value.includes("T") && !match.slice(2).some(Boolean)) return false;
  const [days, hours, minutes, seconds] = match.slice(1).map((part) => BigInt(part || 0));
  const total = days * 86400n + hours * 3600n + minutes * 60n + seconds;
  return total > 0n && total <= 9223372036854775807n;
}

function validDnsHostname(value) {
  if (typeof value !== "string" || value.length > 253 || value.endsWith(".")) return false;
  return value.split(".").every((label) => (
    label.length >= 1
    && label.length <= 63
    && /^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$/.test(label)
  ));
}

function validWebPath(value) {
  if (typeof value !== "string" || !value.startsWith("/") || value.includes("//")) return false;
  if (value === "/") return true;
  const path = value.endsWith("/") ? value.slice(0, -1) : value;
  return path.slice(1).split("/").every((part) => (
    part !== "." && part !== ".." && /^[A-Za-z0-9._~-]+$/.test(part)
  ));
}

function validDestination(value, normalizeLinuxPath) {
  if (typeof value !== "string" || value === "/" || !value.startsWith("/")) return false;
  if (normalizeLinuxPath(value) !== value || /[\u0000-\u001f\u007f\\]/.test(value)) return false;
  return value.slice(1).split("/").every((part) => (
    part !== "." && part !== ".." && /^[A-Za-z0-9._~-]+$/.test(part)
  ));
}

function configurePackage(packageValue) {
  packageValue.disabled = true;
  packageValue.syncrate = "PT1H";
  packageValue.settings.src = "https://registry.npmjs.org";
  packageValue.settings.options = { concurrency: 16, scan_interval: "P7D" };
}

function enterTransition(previous, next, state) {
  state.previous = {
    src: previous.settings.src,
    options: previous.settings.options,
    disabled: previous.disabled,
  };
  previous.disabled = next.disabled;
  next.settings = { ...previous.settings, src: next.settings.src, options: next.settings.options };
}

function leaveTransition(previous, state) {
  if (!state.previous) return;
  previous.disabled = state.previous.disabled;
  previous.settings.src = state.previous.src;
  previous.settings.options = state.previous.options;
}

function validate(packageValue, packagePath, configValue, issues, helpers) {
  const settings = packageValue.settings;
  if (!helpers.isObject(settings)) return;
  if (!validDnsHostname(configValue.hostname)) {
    issues.push({ path: ["hostname"], message: "npm requires a DNS hostname without a scheme, credentials, port, or path.", severity: "error" });
  }
  if (!validWebPath(packageValue.href)) {
    issues.push({ path: [...packagePath, "href"], message: "npm href must be an absolute web path containing safe ASCII components.", severity: "error" });
  }
  if (settings.src !== "https://registry.npmjs.org" && settings.src !== "https://registry.npmjs.org/") {
    issues.push({ path: [...packagePath, "settings", "src"], message: "npm source must be https://registry.npmjs.org with an optional trailing slash.", severity: "error" });
  }
  if (!validDestination(settings.dst, helpers.normalizeLinuxPath)) {
    issues.push({ path: [...packagePath, "settings", "dst"], message: "npm destination must be a normalized, non-root absolute path with safe ASCII components.", severity: "error" });
  } else {
    const privatePath = settings.dst.replace(/\/([^/]+)$/, "/.$1-private");
    for (const [key, other] of Object.entries(configValue.packages)) {
      const dst = other?.settings?.dst;
      if (key === packagePath[1] || typeof dst !== "string" || !dst.startsWith("/")) continue;
      const path = helpers.normalizeLinuxPath(dst);
      if ([settings.dst, privatePath].some((root) => (
        path === "/" || path === root || path.startsWith(`${root}/`) || root.startsWith(`${path}/`)
      ))) {
        issues.push({ path: [...packagePath, "settings", "dst"], message: `npm destination overlaps package ${key}.`, severity: "error" });
      }
    }
  }
  const scanInterval = settings.options?.scan_interval ?? "P7D";
  if (!validPositiveDuration(scanInterval)) {
    issues.push({ path: [...packagePath, "settings", "options", "scan_interval"], message: "npm scan_interval must be a positive ISO 8601 day/hour/minute/second duration.", severity: "error" });
  }
}

export default {
  name: "npm",
  schema,
  configurePackage,
  enterTransition,
  leaveTransition,
  validate,
};
