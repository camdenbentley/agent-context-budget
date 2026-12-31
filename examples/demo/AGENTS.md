# Demo project

This is a small issue tracker with a TypeScript frontend and a Python API.

- Run the test suite before opening a pull request.
- Use clear, short commit messages that describe why the change was made.
- Never commit credentials, tokens, or local environment files.

## Frontend components

React components live in src/components. Keep components small and pass data through typed properties.
Use CSS modules for component styles and avoid adding global styles for individual components.
Every interactive component must support keyboard navigation and provide accessible labels.
Add a component story whenever you introduce a new reusable interface element.

## Commands

```bash
python -m pytest
npm run lint
```
