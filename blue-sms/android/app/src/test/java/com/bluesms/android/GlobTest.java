package com.bluesms.android;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

import java.util.Arrays;
import java.util.Collections;
import java.util.List;

/** Glob semantics must match the client's Python fnmatch. */
public class GlobTest {

    private static List<String> pats(String... p) {
        return Arrays.asList(p);
    }

    @Test
    public void starMatchesEverything() {
        assertTrue(Glob.matches("*", "+5491155551234"));
        assertTrue(Glob.matches("*", ""));
    }

    @Test
    public void prefixGlob() {
        assertTrue(Glob.matches("+54911*", "+5491155551234"));
        assertFalse(Glob.matches("+54911*", "+541155559999"));
    }

    @Test
    public void questionMarkIsOneChar() {
        assertTrue(Glob.matches("+54911555?234", "+549115551234"));
        assertFalse(Glob.matches("+54911555?234", "+5491155234"));
    }

    @Test
    public void charClass() {
        assertTrue(Glob.matches("[+]*", "+54911"));
        assertTrue(Glob.matches("[0-9]*", "91155551234"));
        assertFalse(Glob.matches("[!+]*", "+54911"));
        assertTrue(Glob.matches("[!+]*", "54911"));
    }

    @Test
    public void literalCharsAreEscaped() {
        assertTrue(Glob.matches("a.b", "a.b"));
        assertFalse(Glob.matches("a.b", "axb"));
    }

    @Test
    public void emptyListMatchesNothing() {
        assertFalse(Glob.matches(Collections.<String>emptyList(), "+54911"));
        assertFalse(Glob.matches((List<String>) null, "+54911"));
        assertFalse(Glob.matches("*", null));
    }

    @Test
    public void multiplePatterns() {
        assertTrue(Glob.matches(pats("+54911*", "+54915*"), "+54915555"));
        assertFalse(Glob.matches(pats("+54911*", "+54915*"), "+1222"));
    }

    @Test
    public void unterminatedBracketIsLiteral() {
        assertTrue(Glob.matches("a[", "a["));
        assertFalse(Glob.matches("a[", "ab"));
    }
}
