export default {
    extends: ['@commitlint/config-conventional'],
    rules: {
        'type-enum': [
            2,
            'always',
            [
                'feat',
                'fix',
                'docs',
                'style',
                'refactor',
                'perf',
                'test',
                'build',
                'ci',
                'chore',
                'revert',
            ],
        ],
        'subject-case': [0], // Allow flexible subject case
        // Dependabot writes link tables and changelog lines far past 100 characters.
        'body-max-line-length': [0],
    },
};
