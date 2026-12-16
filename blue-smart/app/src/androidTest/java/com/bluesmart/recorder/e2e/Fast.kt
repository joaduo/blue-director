package com.bluesmart.recorder.e2e

/**
 * Cheap e2e smoke test — UI alone or against the echo backend. The
 * runner's `--fast` keeps only these
 * (`-Pandroid.testInstrumentationRunnerArguments.annotation=…Fast`), so
 * slower levels added later can be filtered out the same way.
 */
@Retention(AnnotationRetention.RUNTIME)
@Target(AnnotationTarget.CLASS, AnnotationTarget.FUNCTION)
annotation class Fast
