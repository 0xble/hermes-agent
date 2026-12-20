# v1.0.7 upstream release workflow fixtures

Exact workflow sources from upstream commit `364f6582025d4c9c85690e1030924699f175b02d`. They exercise the
imported release contract where the fork does not run the upstream controller.
They are test fixtures, not GitHub Actions workflows. Tests prefer the live
repository workflow if one is restored. The fork's actual CI gate and setup
composite action are checked in place.
