# v1.0.8 upstream release workflow fixtures

Exact workflow sources from upstream commit `a6a705983d77be85fa50121eb5f7768f4f6c321d`. They exercise the
imported release contract where the fork does not run the upstream controller.
They are test fixtures, not GitHub Actions workflows. Tests prefer the live
repository workflow if one is restored. The fork's actual CI gate and setup
composite action are checked in place.
