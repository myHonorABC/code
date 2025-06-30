'''
首先确保已经安装了python和jupyter，启动jupyter
'''

from IPython.display import clear_output


from translate import Translator

# 英语翻译中文
translator = Translator(to_lang="chinese")
translation = translator.translate("This is a pen.")
print(translation)

# 中文翻译成英文
translator = Translator(from_lang="chinese", to_lang="english")
translation = translator.translate("碗是在桌子上。")
print(translation)


# import urllib.request
# import urllib.parse
# import json
#
# while True:
#
#     content = input('需要翻译的内容:')
#     if content == "Q":
#         break
#     else:
#         # 翻译内容
#
#         url = 'http://fanyi.youdao.com/translate?smartresult=dict&smartresult=rule&sessionFrom=http://fanyi.youdao.com/'
#         # 有道翻译查询入口
#         data = {  # 表单数据
#             'i': content,
#             'from': 'AUTO',
#             'to': 'AUTO',
#             'smartresult': 'dict',
#             'client': 'fanyideskweb',
#             'doctype': 'json',
#             'version': '2.1',
#             'keyfrom': 'fanyi.web',
#             'action': 'FY_BY_CLICKBUTTION',
#             'typoResult': 'false'
#         }
#
#         # 对POST数据进行编码
#         data = urllib.parse.urlencode(data).encode('utf-8')
#
#         # 发出POST请求并获取HTTP响应
#         response = urllib.request.urlopen(url, data)
#
#         # 获取网页内容，并进行解码解码
#         html = response.read().decode('utf-8')
#
#         # print(html)
#
#         # json解析
#         target = json.loads(html)
#
#         # 输出翻译结果
#         print("\n翻译结果:%s" % target['translateResult'][0][0]['tgt'])
