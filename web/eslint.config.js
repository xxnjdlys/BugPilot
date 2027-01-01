import js from '@eslint/js'
import prettier from 'eslint-config-prettier'
import vue from 'eslint-plugin-vue'
import ts from 'typescript-eslint'
import vueParser from 'vue-eslint-parser'

const issueTerms = '/工单|提单|缺陷(?!流转)/'
const message = '界面文案请用“问题”或“Bug”，保留固定名称“缺陷流转”。'
const issueLiteral = {
  selector: `Literal[value=${issueTerms}], TemplateElement[value.cooked=${issueTerms}]`,
  message,
}

export default ts.config(
  { ignores: ['dist/**', 'src/schema.d.ts'] },
  js.configs.recommended,
  ...ts.configs.recommended,
  ...vue.configs['flat/recommended'],
  {
    files: ['**/*.vue', 'index.html'],
    languageOptions: { parser: vueParser, parserOptions: { parser: ts.parser } },
    rules: {
      'no-undef': 'off',
      'vue/no-restricted-syntax': [
        'error',
        {
          selector:
            'VDocumentFragment > VElement[name=script] > VStartTag:not(:has(VAttribute[key.name=setup]):has(VAttribute[key.name=lang][value.value=ts]))',
          message: '请使用 <script setup lang="ts">。',
        },
        {
          selector: `:matches(VElement[name=template], VElement[name=html]) :matches(VText, VLiteral)[value=${issueTerms}]`,
          message,
        },
        issueLiteral,
      ],
    },
  },
  {
    files: ['src/**/*.{ts,vue}'],
    rules: { 'no-restricted-syntax': ['error', issueLiteral] },
  },
  { rules: { '@typescript-eslint/no-explicit-any': 'error' } },
  prettier,
)
