# Third-party notices

Teky's own code and text are under the [PolyForm Noncommercial 1.0.0](LICENSE) licence. The files
below are not, and that licence grants nothing for them.

## Jake's Resume template (MIT)

`resume/templates/jake.tex.j2` and its rendered test outputs
`backend/tests/fixtures/resume_golden/jake.tex` and `jake-tailored.tex` are adapted from
[jakegut/resume](https://github.com/jakegut/resume), which is based on
[sb2nov/resume](https://github.com/sb2nov/resume). Both are under the MIT licence:

```
MIT License

Copyright (c) 2020 Jake Gutierrez

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

```
The MIT License (MIT)

Copyright (c) 2026 Sourabh Bajaj

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

```

## Captured web pages used as test fixtures

The tests replay trimmed copies of real public careers pages, job-board API responses, robots.txt
files and job-feed excerpts, so the form-filling and search code can be tested offline. They sit
under `backend/tests/fixtures/` (`ats/icims`, `ats/oracle`, `ats/successfactors`, `ats/taleo`,
`captures`, `feeds`) and `extension/test/fixtures/` (the non-synthetic pages). Their content,
including any styles and scripts they keep, belongs to the employers, the applicant-tracking
system vendors and the feed publishers. They are kept only as interoperability test data and will
be removed on request: open an issue or use the contact in [SECURITY.md](SECURITY.md).
Analytics and tracking snippets were removed from these copies.

Some of them embed open-source code under its own licence:

- `backend/tests/fixtures/captures/company-page-404/page-1.html` includes stylesheet code from
  the Divi theme, under the GNU General Public License v2 (header kept in the file).

Files named `*.synthetic.*`, the mock pages in `backend/tests/fixtures/ats_pages/`, and fixtures
whose header says they are synthetic were written for Teky and are under its licence.
