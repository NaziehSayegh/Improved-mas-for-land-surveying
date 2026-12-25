import path from 'path';

// The .prcl file named in the arguments the app was started with, or null.
export function findProjectFile(argv, cwd) {
  const file = argv.find((arg) => !arg.startsWith('-') && arg.toLowerCase().endsWith('.prcl'));
  if (!file) return null;
  const isAbsolute = path.win32.isAbsolute(file) || path.posix.isAbsolute(file);
  return isAbsolute ? file : path.resolve(cwd, file);
}
