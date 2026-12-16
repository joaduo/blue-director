package com.bluesms.android;

import java.util.ArrayList;
import java.util.List;
import java.util.regex.Pattern;

/**
 * Filename-style glob matching (same syntax the client applies with
 * Python's fnmatch): {@code *} any run, {@code ?} one char, {@code [seq]}
 * and {@code [!seq]} character classes. Pure Java — unit-testable off
 * device.
 */
public final class Glob {

    private Glob() {}

    public static boolean matches(List<String> patterns, String value) {
        if (patterns == null || value == null) return false;
        for (String p : patterns) {
            if (p != null && toRegex(p).matcher(value).matches()) return true;
        }
        return false;
    }

    public static boolean matches(String pattern, String value) {
        return pattern != null && value != null
                && toRegex(pattern).matcher(value).matches();
    }

    /** Copies the semantics of Python's fnmatch.translate(). */
    static Pattern toRegex(String glob) {
        StringBuilder out = new StringBuilder();
        int n = glob.length();
        int i = 0;
        while (i < n) {
            char c = glob.charAt(i++);
            switch (c) {
                case '*':
                    out.append(".*");
                    break;
                case '?':
                    out.append('.');
                    break;
                case '[': {
                    int j = i;
                    if (j < n && glob.charAt(j) == '!') j++;
                    if (j < n && glob.charAt(j) == ']') j++;
                    while (j < n && glob.charAt(j) != ']') j++;
                    if (j >= n) {
                        out.append("\\[");
                    } else {
                        String stuff = glob.substring(i, j)
                                .replace("\\", "\\\\");
                        i = j + 1;
                        if (stuff.startsWith("!")) {
                            stuff = "^" + stuff.substring(1);
                        } else if (stuff.startsWith("^")) {
                            stuff = "\\" + stuff;
                        }
                        out.append('[').append(stuff).append(']');
                    }
                    break;
                }
                default:
                    if (!Character.isLetterOrDigit(c)) out.append('\\');
                    out.append(c);
            }
        }
        return Pattern.compile(out.toString(), Pattern.DOTALL);
    }

    /** Parses a JSON array of glob strings (as pushed in `config`). */
    public static List<String> parseJson(org.json.JSONArray arr) {
        List<String> out = new ArrayList<>();
        if (arr == null) return out;
        for (int i = 0; i < arr.length(); i++) {
            String s = arr.optString(i, null);
            if (s != null) out.add(s);
        }
        return out;
    }
}
