# -*- coding: utf-8 -*-
"""
零食商城 · AI 相关视图（2026-11-30 从 views.py 拆出）

为什么拆：
  1. views.py 已经 1300+ 行，改 AI 要在几百行业务代码里翻
  2. 职责分开：这里只有"调模型"的东西，没有业务 CRUD
  3. 面试官打开项目，看到 ai_views.py 就知道 AI 部分在哪

包含三个视图：
  · AiDescriptionView   —— AI 生成商品描述（管理端按钮，IsAdminUser）
  · AiSearchView        —— AI 导购 · 非流式（返回完整 JSON，备份通道）
  · AiSearchStreamView  —— AI 导购 · 流式 SSE（前端 ai.js 用的是这个）

共用零件（TOOLS / _search / _build_system / _save_history / _ask 等）
都写在 AiSearchView 里，流式版开头直接"借用"。
⚠️ 改这些零件，两个接口同时生效 —— 这是引用共用的两面性。
"""
import json
import requests
from functools import partial

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.http import StreamingHttpResponse

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, IsAdminUser

from product.models import Category, Product, Cart


# ===== 2026-10-13：AI 生成商品描述（第一个 LLM 业务接口）=====
class AiDescriptionView(APIView):
    '''
    AI 生成商品描述：POST /snack/product/aiDescription
        管理端商品表单点「AI 生成」→ 拿到文案填进描述框。
        权限用 IsAdminUser：因为每次调用都消耗 token（花钱），不能开放给所有人。
    '''
    permission_classes = [IsAdminUser]

    def post(self,request):
        # ① 取前端传来的商品信息
        name = (request.data.get('name') or '').strip()
        if not name:
            return Response({'code':400,'msg':'商品名不能为空'})
        category = request.data.get('category') or '零食'
        price = request.data.get('price') or ''

        # ② 拼 prompt —— 这一步就是图里说的「数据注入」，
        #    是 AI 应用的业务价值所在：把「你的数据」塞进「通用模型」的嘴里
        prompt = (
            f'你是一个零食电商的文案专家，请为下面这个商品写一段吸引人的描述：\n'
            f'- 商品名称：{name}\n'
            f'- 所属分类：{category}\n'
            f'- 价格：{price} 元\n'
            f'要求：1) 100 字以内；2) 突出口感或卖点；3) 不要堆砌感叹号；'
            f'4) 只输出描述本身，不要任何前缀、解释或引号。'
        )

        # ③ 调大模型
        try:
            resp = requests.post(
                'https://api.siliconflow.cn/v1/chat/completions',
                headers = {'Authorization':f'Bearer {settings.SILICONFLOW_API_KEY}'},
                json = {
                    'model':'Qwen/Qwen2.5-7B-Instruct',
                    'messages':[{'role':'user','content':prompt}],
                    'max_tokens':300,                 # 限制输出长度 ⇒ 控成本，也防跑飞
                    'temperature':0.8,              # 稍高 = 更有创意（0 会非常死板）
                },
                timeout = 30,            # 模型可能慢，必须设超时，否则请求会一直挂着
            )
            data = resp.json()

        except Exception as e:
            # ④ 外部服务失败 ≠ 我们的接口崩了，要给它包一层友好返回
            return Response({'code':500,'msg':f'AI 调用失败：{e}'})

        # ⑤ 按 OpenAI 规范取出文案
        content = data['choices'][0]['message']['content'].strip()
        return Response({'code':200,'msg':'操作成功','data':content})

# ===========================================================================
# AI 智能导购接口
class AiSearchView(APIView):
    '''POST /snack/product/aiSearch  {"question": "有什么不辣的零食"}

    2026-10-27：从「手搓」换成官方 tools 版
    - 不用再解析自由文本（tool_calls 是结构化的）
    - 不用再猜参数名（parameters.properties 已经限定）
    '''
    permission_classes = [IsAuthenticated]      # 导购是给用户的，不是管理员

    API = 'https://api.siliconflow.cn/v1/chat/completions'
    MODEL = 'Qwen/Qwen2.5-7B-Instruct'

    WRITE_TOOLS = {'add_to_cart'}       # 白名单

    # ========== 工具说明书（给模型看的"菜单"）==========
    # 注意：这里声明的参数，必须和下面的 _search 完全一致
    TOOLS = [{
        'type': 'function',
        'function': {
            'name': 'search_product',
            'description': '按关键词/分类/价格查询【具体商品】，返回商品列表。'
                           '用户想看到买什么的时候用它，不要用 list_categories 代替',
            'parameters': {
                'type': 'object',
                'properties': {
                    'keyword':   {'type': 'string', 'description': '商品名或具体品类词，如"巧克力""薯片""饼干"。'
                                                                    '用户说一个具体东西时用它。'
                                                                    '注意：它和 category 是"同时满足"的关系，'
                                                                    '除非用户明确说"XX分类里的YY"，否则只填这一个'},
                    'category':  {'type': 'string', 'description': '店里的粗分类，只能是上面那10个之一。'
                                                                    '用户说的词不是分类名时，不要填它'},
                    'max_price': {'type': 'number',
                                  'description': '价格上限。用户说"X元以内/不超过X/便宜点"时填'},
                    'min_price': {'type': 'number',
                                  'description': '价格下限。用户说"X元以上/至少X/超过X"时填'},
                    'order_by':  {'type': 'string',
                                  'enum': ['price_asc', 'price_desc'],
                                  'description': '排序方式。用户问"最便宜/最低价/哪个便宜"填 price_asc；'
                                                 '问"最贵/最高价"填 price_desc。'
                                                 '不要自己比较价格，传这个参数让我来排'},
                },
                'required': [],
            },
        },
    }, {                                    # ← 新增这道
            'type': 'function',
            'function': {
                'name': 'list_categories',
                'description': '列出店里所有商品分类及每类数量。用户问"有哪些分类/卖什么种类"时用'
                               '仅在用户明确问分类时用',
                'parameters': {'type': 'object', 'properties': {}, 'required': []},
            },
        },
        {            # ← 工具③：写操作
            'type':'function',
            'function':{
                'name':'add_to_cart',
                'description':'把商品加入当前用户的购物车。'
                               '只在用户明确说要买/要加购时调用',
                'parameters':{'type':'object',
                             'properties':{
                                 'name':{'type':'string',
                                        'description': '商品名，必须是 search_product 查出来的名字，一个字都不要改'},
                                 'qty':{'type':'integer','description':'数量，默认 1'},
                             },
                              'required':['name'],
                             },
                    },
        },
        {
            # ← 工具④：查购物车（只读）
            'type':'function',
            'function':{
                'name':'list_cart',
                'description':'查看当前用户购物车里有什么：商品名、单价、数量、小计、合计。'
                               '用户问"我买了什么 / 购物车里有什么 / 一共多少钱"时用',
                'parameters':{'type':'object','properties':{},'required':[]},
            },
        },
    ]

    def post(self,request):
        question = (request.data.get('question') or '').strip()
        if not question:
            return Response({'code':400,'msg':'问题不能为空'})

        # ① 把"我库里有什么分类"告诉它 —— 不告诉，它就瞎猜
        system = self._build_system()

        # ①.5 取这个用户的历史（存在 Redis 里，key 带 user.id ⇒ 天然隔离）
        # 会话号：前端传就按传的，没传就落到 default（旧调用不会坏）
        sid = str(request.data.get('session_id') or 'default').strip()[:32] or 'default'
        cache_key = f'ai_history:{request.user.id}:{sid}'
        history = cache.get(cache_key) or []

        msgs = ([{'role': 'system', 'content': system}]
                + history
                + [{'role': 'user', 'content': question}])
        '''
        完全等价于这种更好懂的写法：
        msgs = []
        msgs.append({'role': 'system', 'content': system})
        msgs.extend(history)                                   # ← 注意是 extend,里面的元素一个个倒进来（摊平）
        msgs.append({'role': 'user', 'content': question})
        '''

        # ② 分发表：工具名 → 方法（self. 已经绑定好了，可以直接调）
        handlers = {
            'search_product':self._search,
            'list_categories':self._list_categories,
            # partial 的作用：把一个参数预先固定住，剩下的留给别人传。
            # 等价于"先把 user 焊进去"，调用时只差 name 和 qty
            'add_to_cart':partial(self._add_to_cart,request.user.id),
            'list_cart':partial(self._list_cart,request.user.id),
        }

        products = []       # 最后要交给前端的那份
        total_count = 0      # ← 新增：符合条件的总数，前端显示"共 N 款"
        total_price = ''         # 购物车合计（只有 list_cart 会填）
        reply = ''

        # ③ 主循环：问 → 判 → 干 → 记
        for i in range(1,6):            # 最多 5 轮，保险丝
            try:
                msg = self._ask(msgs)
            except RuntimeError as e:
                print(f'[ai] 调用失败：{e}')  # 日志留痕，方便排查
                return Response({'code': 500, 'msg': 'AI 现在有点忙，稍后再试','total': total_count,
                                 'data': {'reply': '我这边暂时连不上，稍等一下再问我一次？',
                                          'products': products}})
            calls = msg.get('tool_calls')

            if not calls:               # 它答完了
                reply = msg.get('content') or ''
                break

            msgs.append(msg)            # 记：它这张单子

            for call in calls:          # 一轮可能点好几道菜
                name = call['function']['name']
                args = json.loads(call['function']['arguments'])
                '''
                json.loads() — 字符串 → Python 对象
                json.load() — 文件对象 → Python 对象
                json.dumps() — Python 对象 → 字符串
                json.dump() — Python 对象 → 写入文件
                '''

                if name not in handlers:  # 模型点了个菜单上没有的
                    result = {'error': f'没有这个工具：{name}'}
                else:
                    result = handlers[name](**args)

                if isinstance(result, dict) and 'products' in result:
                    products = result['products']
                    total_count = result.get('total',len(products))
                    total_price = result.get('total_price') or ''
                    print(f'[ai] {name}({args}) → 总共 {result["total"]} 条，显示 {result["shown"]} 条')
                else:
                    print(f'[ai] {name}({args}) → {len(result)} 项')

                msgs.append({
                    'role': 'tool',
                    'tool_call_id': call['id'],
                    'content': json.dumps(result, ensure_ascii=False),
                })
        # ④.5 存回去：去掉 system，只留最近 6 轮，30 分钟过期
        self._save_history(cache_key, msgs[1:])
        '''
        enumerate(turns)
        # → (0, turns[0]), (1, turns[1]), (2, turns[2]) ...   给每个元素配上序号
        
        for i, m in enumerate(turns)
        # → i 拿序号，m 拿元素
        
        if m['role'] == 'user'
        # → 只要 role 是 user 的
        
        [i for ...]
        # → 把 i 收集成列表
        -------------------------------------
        更笨、但最不容易看错的写法：
        user_idx = []
        for i in range(len(turns)):
            if turns[i]['role'] == 'user':
                user_idx.append(i)
        '''

        # ④ 收尾：模型没给话，自己拼一句
        if not reply:
            if products:
                reply = '推荐：' + '、'.join(p['name'] for p in products)
            else:
                reply = f'没找到符合「{question}」的商品，换个说法试试？'

        return Response({'code': 200, 'msg': '操作成功',
                         'data': {'reply': reply,
                                  'products': products,
                                  'total': total_count,
                                  'total_price': total_price}})

    def _search(self,keyword=None,category=None,max_price=None,min_price=None,order_by=None):
        '''工具本体：真的查数据库'''
        qs = Product.objects.select_related('category')

        if keyword:      # 模型传了 keyword 才进这个分支
            qs = qs.filter(Q(name__icontains=keyword)
                           | Q(description__icontains=keyword)
                           | Q(category__name__iexact=keyword))
            '''
            Q(name__icontains=keyword) —— 商品名字里包含这个关键词（icontains = 不区分大小写的 LIKE '%keyword%'）
            Q(description__icontains=keyword) —— 或者描述里包含'''

        if category:
            # 模型可能给 "甜食,饼干" 这种逗号串 —— 拆开，多个分类用「或」
            names = [c.strip() for c in category.replace('，', ',').split(',') if c.strip()]
            if names:
                q = Q()
                for n in names:
                    q |= Q(category__name__icontains=n)   # 多个分类用「或」拼起来,链式 filter() = AND，这里必须用 OR。
                qs = qs.filter(q)
            '''
            为什么要这么写？因为模型填的 category 可能是各种格式：
            模型可能填的             你要的效果
            "饼干"                  查分类名含"饼干"的商品
            "甜食,饼干"             查分类是"甜食"或"饼干"的商品
            "甜食，饼干"             同上，但用了中文逗号
            " 饼干 , 薯片 "          有空格、多余逗号
            '''
            '''
            输入：category = "甜食，饼干, 薯片 "
            ① .replace('，', ',')    → "甜食,饼干, 薯片 "
            ② .split(',')            → ["甜食", "饼干", " 薯片 "]
            ③ c.strip()              → 去空格 → "薯片"
            ④ if c.strip()           → 过滤掉空字符串
            最终：names = ["甜食", "饼干", "薯片"]
            '''
        if max_price:       # 价格过滤
            qs = qs.filter(price__lte=max_price)
        if min_price:
            qs = qs.filter(price__gte=min_price)

        # 排序：只认白名单
        ORDER = {'price_asc':'price','price_desc':'-price'}
        if order_by in ORDER:       # ← 不在白名单，就当成没传，悄悄忽略
            qs = qs.order_by(ORDER[order_by])

        # 原来是 return qs[:5]
        #  返回"小票"而不是 QuerySet
        # 理由：工具结果要 json.dumps 回喂给模型，QuerySet 序列化不了
        # 返回"小票"+ 总量，而不是 QuerySet
        # 理由① QuerySet 没法 json.dumps
        # 理由② 必须告诉模型"总共多少 / 我只给你看了几条"，否则它以为这些就是全部
        items = [{'name': p.name, 'price': str(p.price), 'desc': p.description}
                     for p in qs[:5]]
        return {'total': qs.count(), 'shown': len(items), 'products': items}       # 只返回前 5 条结果。为什么？防止模型一次拿到几百条商品，token 爆炸。
    '''
    完整 SQL 长什么样,假设模型填了 {"keyword":"薯片","max_price":15,"category":"膨化"}：
    
    SELECT product.*, category.name
    FROM product
    LEFT JOIN category ON product.category_id = category.id
    WHERE (product.name LIKE '%薯片%' OR product.description LIKE '%薯片%')
      AND (category.name LIKE '%膨化%')
      AND product.price <= 15
    ORDER BY ...   -- Django 默认按主键
    LIMIT 5;
    '''

    def _list_categories(self):
        '''工具本体②：统计每个分类有多少商品'''
        stat = {}
        for name in Product.objects.values_list('category__name',flat=True):
            if name:             # 没分类的商品跳过
                stat[name] = stat.get(name, 0) + 1
        return stat

    def _build_system(self):
        '''system 只写一份：非流式和流式都用它
        之前两份复制粘贴，改一边忘另一边（11/26 就漏了流式版）'''
        cats = list(Category.objects.values_list('name',flat=True))
        return (
            f'你是零食商城的导购助手。本店商品分类只有这些：{cats}\n'
            '你有四个工具：search_product（按关键词/分类/价格查商品）、'
            'list_categories（查有哪些分类、各多少个）、'
            'list_cart（查当前用户购物车里有什么）、'
            'add_to_cart（把商品加入当前用户的购物车）。\n'
            '\n'
            '【怎么回答问题】\n'
            '前端会把商品渲染成卡片，名字和价格都在卡片上。\n'
            '你只回一句话，不要逐条复述商品名和价格。\n'
            '- 问"有什么零食/推荐点吃的"（没说具体品类）→ 说几款具体商品，'
            '【不要报分类清单】\n'
            '- 问"有哪些分类/卖什么种类" → 报分类\n'
            '- 问"最便宜/最贵" → 直接说那一款叫什么、多少钱\n'
            '- 问"多少钱" → 直接说价格\n'
            '\n'
            '【调哪个工具】\n'
            '- 问"有哪些分类/卖什么种类/都有什么类别" → list_categories\n'
            '- 问"XX分类里有哪些 / XX类有什么" → search_product，category 填那个分类名\n'
            '- 其余商品问题（有什么零食、多少钱、推荐） → search_product\n'
            '- 用户说"买/要/加购/加入购物车/来一个" → add_to_cart，'
            'name 填查出来的商品名（一个字都不要改）\n'
            '- 用户问"购物车里有什么/我买了什么/一共多少钱" → list_cart\n'
            '\n'
            '【search_product 填什么参数】\n'
            '- 用户说的词完全等于上面某个分类名 → 填 category，keyword 留空\n'
            '- 否则 → 填 keyword，category 留空\n'
            '- 两个不要同时填（会同时生效，漏掉结果）\n'
            '\n'
            '【最重要的一条，回答之前必须先做到】\n'
            '上面说的"怎么回答"，前提是你手上已经有真数据。\n'
            '用户只要提到商品、价格、分类、推荐、有没有某样东西，'
            '你【必须先调用工具查库】，查完才能开口。\n'
            '你不知道店里有什么。没查库之前，你说的每一句都是编的。\n'
            '\n'
            '禁止说"让我查一下/我去查查"这种话 —— 要查就直接调工具，不要先声明。\n'
        )

    def _save_history(self,cache_key,turns):
        '''存历史：按"轮"截断到最近 6 轮（不能按条切，会切出孤儿 tool）'''
        user_idx = [i for i,m in enumerate(turns) if m.get('role') == 'user']
        if len(user_idx) > 6:
            turns = turns[user_idx[-6]:]
        cache.set(cache_key,turns,1800)

    def _add_to_cart(self,user,name,qty=1):
        '''工具本体③：真加购物车
        第一个参数 user 不由模型传，是 partial 预先焊进来的'''
        # ① 模型给的是名字，不是 id —— 先查出来
        product = Product.objects.filter(name__icontains=name).first()
        if not product:
            return {'error': f'没找到商品：{name}，先用 search_product 查一下'}

        # ② 车里已有这个商品 → 数量累加；没有 → 新建一条
        item = Cart.objects.filter(user_id=user,product=product).first()
        if item:
            item.quantity += qty
            item.save()
        else:
            Cart.objects.create(user_id=user,product=product,quantity=qty)

        # ③ 回执：让它能说清"加了几件、车里现在几件"
        return {'ok': True,
                'name': product.name,
                'qty': qty,
                'cart_count': Cart.objects.filter(user_id=user).count()}

    def _list_cart(self,user):
        '''工具本体④：查当前用户的购物车（只读，不改任何东西）
        注意 user 这里传的是 user_id（整数），跟 _add_to_cart 一样'''

        # select_related：一次把商品信息也查出来，不然循环里每条都要再查一次库（N+1）
        items = Cart.objects.filter(user_id=user).select_related('product')

        rows, total = [],0
        for c in items:
            sub = c.product.price * c.quantity
            total += sub
            rows.append({'name':c.product.name,
                         'price':str(c.product.price),
                         'qty':c.quantity,
                         'subtotal':str(sub)})

        return {'total':len(rows),              # 有几种（前端卡片显示"共 N 款"）
                'total_price':str(total),       # 合计金额
                'products':rows}

    # ========== 电话线：注意返回的是整个 message ==========
    def _ask(self, messages):
        try:
            r = requests.post(
                self.API,
                headers={'Authorization': f'Bearer {settings.SILICONFLOW_API_KEY}'},
                json={'model': self.MODEL,
                      'messages': messages,
                      'max_tokens': 400,
                      'temperature': 0.2,
                      'tools': self.TOOLS},
                timeout=30,
            )
            return r.json()['choices'][0]['message']
        except Exception as e:
            raise RuntimeError(f'AI 调用失败：{e}')

    # ================流式电话线,不返回整段，一小块一小块 yield 出来===================
    def _ask_stream(self,messages):
        # 键名固定这几个：model / messages / max_tokens / temperature / stream
        # 带 s 的两个：messages、max_tokens  ← 每次照抄，别凭手感
        r = requests.post(
            self.API,
            headers={'Authorization':f'Bearer {settings.SILICONFLOW_API_KEY}'},
            json={'model':self.MODEL,
                  'messages':messages,
                  'max_tokens':400,
                  'temperature':0.2,
                  'tools':self.TOOLS,
                  'stream':True},   # ① 给模型的
            stream=True,             # ② 给 requests 的
            timeout=30,
        )

        for line in r.iter_lines():
            # ① 空行跳过
            if not line:
                continue
            # ② bytes 要 decode('utf-8')
            line = line.decode('utf-8')
            # ③ 必须以 'data:' 开头，否则跳过
            if not line.startswith('data'):
                continue
            # ④ 去掉前缀 → strip() → 如果是 '[DONE]' 就 break
            data_str = line[len('data:'):].strip()
            if data_str == '[DONE]':
                break
            # ⑤ 否则 json.loads → 取 delta → 取 content
            chunk = json.loads(data_str)
            delta = chunk['choices'][0].get('delta',{})
            content = delta.get('content')
            # ⑥ content 有值就 yield
            if content:
                yield content

'''
        整个方法的工作过程:
        
        假设前端发来：
        POST /snack/product/aiSearch
        {"question": "有什么不辣的零食推荐"}
        
        第一次请求:
        msg = self._ask(msgs)    # ← 第一次联网
        
        此时发给模型的 msgs：
            [{'role': 'system', 'content': '你是零食商城的导购助手。\n本店商品的分类只有这些：[\'膨化食品\', \'糖果\', \'饮料\', \'辣味零食\']\n
            【硬规则】只要用户提到口味、价格、品类、推荐……你必须先调用工具 search_product……'},
            {'role': 'user', 'content': '有什么不辣的零食推荐'}]
        还附带了 tools=self.TOOLS（工具菜单）。
        
        🧠 模型的"内心独白"（第一次请求）
        收到任务了。让我看看……
        system 说：我是导购，店里分类有膨化食品、糖果、饮料、辣味零食。硬规则是——只要用户提到口味、推荐，我必须先调 search_product 查库，不许凭记忆回答。
        用户问："有什么不辣的零食推荐"
        分析：
        "不辣" → 这是口味词 ✅
        "零食推荐" → 这是推荐请求 ✅
        触发硬规则 → 我必须调工具
        我能直接回答吗？不能。我不知道店里具体有哪些不辣的商品。system 明确说了"不许凭记忆回答商品问题"。
        那调什么工具？search_product。
        传什么参数？
        keyword：用户说"不辣"，传 "不辣" ← 模型不知道函数里怎么筛，但它知道 keyword 是"商品名或口味词"
        category：不确定，不传
        max_price / min_price：没提价格，不传
        好，填单。
        
        输出的msg:
            {
                'role': 'assistant',
                'content': None,          # ← 没有自然语言内容
                'tool_calls': [{
                    'id': 'call_abc123',
                    'type': 'function',
                    'function': {
                        'name': 'search_product',
                        'arguments': '{"keyword":"不辣"}'    # ← 模型填的单
                    }
                }]
            }
        注意：content 是 None。模型这次没说一句话，只填了工单。
        
        代码做了什么（两次请求之间）:
            call = calls[0]
            args = json.loads(call['function']['arguments'])
            # args = {'keyword': '不辣'}
            
            items = self._search(**args)
            # → Django ORM 查数据库
            # → SELECT * FROM product WHERE name LIKE '%不辣%' OR description LIKE '%不辣%' LIMIT 5
            # → 假设返回：[原味薯片(¥5), 草莓软糖(¥8)]
            
            brief = [{'name': '原味薯片', 'price': '5', 'desc': '...'},
                     {'name': '草莓软糖', 'price': '8', 'desc': '...'}]
        
        然后：
            msgs.append(msg)     # 把模型第一次的回复（含 tool_calls）原样放回
            msgs.append({
                'role': 'tool',
                'tool_call_id': 'call_abc123',
                'content': '[{"name":"原味薯片","price":"5",...},{"name":"草莓软糖","price":"8",...}]'
            })
                
        第二次请求
        此时 msgs 的完整内容
        [
            # ① system
            {'role': 'system', 'content': '你是零食商城的导购助手。\n本店商品的分类只有这些：[\'膨化食品\', \'糖果\', \'饮料\', \'辣味零食\']\n...'},
        
            # ② user
            {'role': 'user', 'content': '有什么不辣的零食推荐'},
        
            # ③ assistant（第一次回复，含 tool_calls）
            {'role': 'assistant', 'content': None, 'tool_calls': [{
                'id': 'call_abc123',
                'function': {'name': 'search_product', 'arguments': '{"keyword":"不辣"}'}
            }]},
        
            # ④ tool（代码执行结果）
            {'role': 'tool', 'tool_call_id': 'call_abc123', 'content': '[{"name":"原味薯片","price":"5","desc":"..."},
                {"name":"草莓软糖","price":"8","desc":"..."}]'}
        ]
        
        🧠 模型的"内心独白"（第二次请求）
            又收到请求了。让我看看完整上下文……
            system：我是导购，硬规则是必须先查库。
            user：有什么不辣的零食推荐
            我之前：调了 search_product，keyword="不辣"
            tool 返回：查到了 2 个商品——原味薯片（5元）、草莓软糖（8元）
            好，现在我有了真实数据。system 说不许凭记忆回答，现在我有库里的真实结果了，可以组织回答了。
            怎么组织？
            语气：导购应该热情、友好
            内容：推荐这两个商品，说明它们不辣，提一下价格
            格式：自然语言，不用 JSON
            写回答。
        
        📤 模型第二次请求的实际输出（final）
            {
                'role': 'assistant',
                'content': '为您推荐以下不辣的零食：\n1. 原味薯片（¥5）—— 经典原味，酥脆不辣\n2. 草莓软糖（¥8）—— 香甜草莓味，
                    不含辣味\n都是店里销量不错的不辣选择哦！',
                'tool_calls': None       # ← 这次没有 tool_calls，直接给答案
            }
        注意：这次 tool_calls 没了，content 有内容。模型"交卷"了。
        
        
        '''

# ====================================================================================
# 流式
class AiSearchStreamView(APIView):
    '''流式版 AI 导购：边查边吐'''
    permission_classes = [IsAuthenticated]
    # permission_classes = [AllowAny]

    # 复用 AiSearchView 的工具菜单、电话线、查询方法
    TOOLS = AiSearchView.TOOLS
    API = AiSearchView.API
    MODEL = AiSearchView.MODEL
    _search = AiSearchView._search
    _list_categories = AiSearchView._list_categories
    _ask = AiSearchView._ask
    _ask_stream = AiSearchView._ask_stream
    WRITE_TOOLS = AiSearchView.WRITE_TOOLS  # ← 新增
    _build_system = AiSearchView._build_system  # ← 新增
    _save_history = AiSearchView._save_history  # ← 新增
    _add_to_cart = AiSearchView._add_to_cart  # ← 新增（原来漏了）
    _list_cart = AiSearchView._list_cart

    @staticmethod
    def _sse(event,data):
        '''拼一条 SSE 事件（注意：data 里的换行要逐行加前缀）'''
        body = '\n'.join(f'data: {line}' for line in str(data).split('\n'))
        return f'event:{event}\n{body}\n\n'

    def post(self,request):
        question = (request.data.get('question') or '').strip()
        if not question:
            return Response({'code':400,'msg':'问题不能为空'})

        sid = str(request.data.get('session_id') or 'default').strip()[:32] or 'default'

        # ⚠️ 校验放在流开始【之前】—— 一旦开始流，就没法再改状态码了
        return StreamingHttpResponse(
            self._gen(request.user.id,sid,question),
            content_type='text/event-stream; charset=utf-8',
        )

    def _gen(self,user_id,sid,question):
        try:
            cache_key = f'ai_history:{user_id}:{sid}'
            pending_key = f'ai_pending:{user_id}:{sid}'

            # ★ 先看有没有待确认的单子 —— 有就直接处理，不惊动模型
            p = cache.get(pending_key)
            if p:
                history = cache.get(cache_key) or []
                pname = p['args'].get('name','')

                # 先判取消（因为"不可以"里含"可以"，顺序反了会误判）
                if any(k in question for k in ('算了', '不用', '取消', '不要', '别')):
                    cache.delete(pending_key)
                    reply = f'好的，没有加「{pname}」'
                elif any(k in question for k in ('确认', '好的', '可以', '加吧', '是的')):
                    r = self._add_to_cart(user_id,**p['args'])
                    cache.delete((pending_key))
                    reply = f'好的，已加入「{r.get("name", pname)}」。购物车现有 {r.get("cart_count", 0)} 件。'
                else:
                    reply = None         # 说的不是确认也不是取消 → 当普通提问，往下走

                if reply:
                    history.append({'role': 'user', 'content': question})
                    history.append({'role': 'assistant', 'content': reply})
                    self._save_history(cache_key, history)
                    yield self._sse('text', reply)
                    return  # ★ 不调模型，done 由 finally 发

            # ① 把"我库里有什么分类"告诉它 —— 不告诉，它就瞎猜
            # ①.5 取这个用户的历史（存在 Redis 里，key 带 user.id ⇒ 天然隔离）
            # 会话号：前端传就按传的，没传就落到 default（旧调用不会坏）
            cache_key = f'ai_history:{user_id}:{sid}'
            system = self._build_system()
            history = cache.get(cache_key) or []

            msgs = ([{'role': 'system', 'content': system}]
                    + history
                    + [{'role': 'user', 'content': question}])

            # ② 分发表：工具名 → 方法（self. 已经绑定好了，可以直接调）
            handlers = {
                'search_product': self._search,
                'list_categories': self._list_categories,
                'add_to_cart': partial(self._add_to_cart,  user_id),  # ← user_id 是整数，Django 认
                'list_cart':partial(self._list_cart,user_id),
            }

            products = []  # 最后要交给前端的那份
            total_count = 0  # ← 新增：符合条件的总数，前端显示"共 N 款"
            total_price = ''  # 购物车合计（只有 list_cart 会填）
            sent = False                    # 商品卡片发过没有

            # ③ 主循环：问 → 判 → 干 → 记
            used_tool = False    # 这一轮到底有没有【真的执行过】工具（兜底要用）

            # ③ 主循环：问 → 判 → 干 → 记
            for i in range(1, 6):  # 最多 5 轮，保险丝
                msg = self._ask(msgs)
                calls = msg.get('tool_calls')

                if not calls:  # 它答完了
                    break   # ← 不需要工具了，退出

                msgs.append(msg)  # 记：它这张单子

                for call in calls:  # 一轮可能点好几道菜
                    name = call['function']['name']
                    args = json.loads(call['function']['arguments'])
                    '''
                    json.loads() — 字符串 → Python 对象
                    json.load() — 文件对象 → Python 对象
                    json.dumps() — Python 对象 → 字符串
                    json.dump() — Python 对象 → 写入文件
                    '''

                    if name not in handlers:  # 模型点了个菜单上没有的
                        result = {'error': f'没有这个工具：{name}'}
                    elif name in self.WRITE_TOOLS:  # ★ 写操作：不执行，只记单子
                        cache.set(pending_key,
                                  {'name': name, 'args': args, 'call_id': call['id']},
                                  300)  # 5 分钟过期
                        result = {'status': 'pending_confirmation',
                                  'executed': False,
                                  'message': '【尚未执行】等待用户确认'}
                        print(f'[ai] 拦下 {name}({args})，已记单子')
                    else:
                        result = handlers[name](**args)
                        used_tool = True  # ← 明天用
                        print(f'[ai] {name}({args}) → {len(result)} 项')  # ← 今天先加

                    if isinstance(result, dict) and 'products' in result:
                        products = result['products']
                        total_price = result.get('total_price') or ''
                        total_count = result.get('total',len(products))

                    msgs.append({'role': 'tool',
                                'tool_call_id': call['id'],
                                'content': json.dumps(result, ensure_ascii=False),})

                # 这一轮跑完，有商品就发一张卡片
                if products and not sent:
                    yield self._sse('products',json.dumps(
                        {'products':products,'total':total_count,
                         'total_price':total_price},
                        ensure_ascii=False))
                    sent = True

                p = cache.get(pending_key)
                if p:
                    yield self._sse('pending',json.dumps({
                        'action':p['name'],
                        'args':p['args'],
                        'hint':f'要帮你加「{p["args"].get("name", "")}」吗？',
                    },ensure_ascii=False))
                    self._save_history(cache_key,msgs[1:])
                    return      # ← done 由 finally 发，这里不重复发

            # ---------- ①.5 兜底：一次工具都没调，不许它开口 ----------
            # 为什么要有这一步：7B 模型经常会绕开工具直接"编"（编价格、编品牌）。
            # 调 prompt 治不住（它读了规则照样编），只能在代码上堵死这条路。
            if not used_tool:
                # 最近几轮里已经有 tool 结果 → 说明"刚查过"，允许直接用，不拦
                recent_has_tool = any(m.get('role') == 'tool' for m in msgs[-8:])
                # 问候/闲聊放行，其余一律拦 —— 宁可误拦（说一句"我再查查"），不可漏放
                greet = ('你好', '您好', 'hello', '谢谢', '在吗',
                         '你是谁', '你能做什么', '你能干什么', '再见')
                if not recent_has_tool and not any(w in question.lower() for w in greet):
                    reply = '这个我得查一下才能答，换个说法再问一次？'
                    print('[ai] 兜底：这一轮没调任何工具，回答已被拦截')
                    yield self._sse('text', reply)
                    msgs.append({'role': 'assistant', 'content': reply})
                    self._save_history(cache_key, msgs[1:])
                    return

            # ---------- ② 流式生成最终回答 ----------
            answer = ''
            for piece in self._ask_stream(msgs):
                answer += piece
                yield self._sse('text',piece)

            # ---------- ③ 存历史（和 post() 一样） ----------
            if answer:
                msgs.append({'role':'assistant','content':answer})
                turns = msgs[1:]        # ③ 去掉 system
                user_idx = [i for i,m in enumerate(turns) if m['role'] == 'user']       # ④ 找出所有"用户说话"的位置
                if len(user_idx) > 6:
                    turns = turns[user_idx[-6]:]                # ⑥ 从倒数第 6 个 user 开始切
                cache.set(cache_key,turns,1800)

        except Exception as e:
            yield self._sse('error', json.dumps({'msg': str(e)}, ensure_ascii=False))
        finally:
            yield self._sse('done', '')
'''
七步流水线
① question ──── 一句话（前端传来的）
     ↓ 拼 system + 历史
② msgs ──────── 一坨列表（要发给模型的东西）
     ↓ 问模型
③ msg ───────── 一次回答（要么是"我要查库"，要么是"这是我的答案"）
     ↓ 如果是"我要查库"
④ result ────── 查库结果（字典：total/shown/products）
     ↓ 如果里面有 products
⑤ products ──── 给前端的卡片（立刻发出去）
     ↓ 最后再流式问一次
⑥ text ──────── 一个个字（边收边发）
     ↓ 拼起来
⑦ answer ────── 完整回答（存回 Redis，下次接着聊）
=======================================================
四层图
┌─ ① 菜单层 ────────────────────────────────┐
│  TOOLS = [...]                            │  ← 告诉模型"你能点这两道菜"
│  说明书：名字、作用、参数                    │
└──────────────────┬────────────────────────┘
                   ↓ 随请求发出去
┌─ ② 点单层 ────────────────────────────────┐
│  calls = msg.get('tool_calls')            │  ← 模型说"我要查这个、还有这个"
│  它只点单，不干活                           │
└──────────────────┬────────────────────────┘
                   ↓ 你的代码接手
┌─ ③ 干活层 ────────────────────────────────┐
│  handlers[name](**args)                   │  ← 查表找函数，真去查库
│  handlers = {'名字': 函数对象}              │
└──────────────────┬────────────────────────┘
                   ↓
┌─ ④ 汇报层 ────────────────────────────────┐
│  msgs.append({'role':'tool',              │  ← 结果配好对，喂回去
│               'tool_call_id': ...,        │
│               'content': ...})            │
└───────────────────────────────────────────┘
'''

'''
┌─────────────────────────────────────────────────────────────────┐
│                    非流式 AiSearchView                          │
├─────────────────────────────────────────────────────────────────┤
│  ① 校验 → ② system → ③ Redis 历史 → ④ msgs                   │
│  ⑤ handlers 分发表                                              │
│  ⑥ for i in 1..6:                                              │
│       _ask(msgs)                                               │
│       ├─ 无 tool_calls → reply=content → break                 │
│       └─ 有 tool_calls → append msg → 执行工具 → append tool    │
│  ⑦ Redis 存历史                                                │
│  ⑧ 兜底：没 reply 就拼一句                                      │
│  ⑨ return JSON {reply, products, total}                         │
│  请求次数 = 循环轮数（1~5次 _ask）                               │
└─────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│                    流式 AiSearchStreamView                       │
├─────────────────────────────────────────────────────────────────┤
│  ① 校验 → ② system → ③ Redis 历史 → ④ msgs                   │
│  ② handlers 分发表                                              │
│  ③ for i in 1..6:   ← 和非流式完全一样的循环                    │
│       _ask(msgs)                                               │
│       ├─ 无 tool_calls → break                                 │
│       └─ 有 tool_calls → append msg → 执行工具 → append tool    │
│       每轮：有商品且没发过 → yield SSE products                  │
│  ④ _ask_stream(msgs)  ← 额外1次流式请求，边生成边 yield text    │
│  ⑤ yield event:done                                            │
│  ⑥ Redis 存历史                                                │
│  请求次数 = 循环轮数 + 1（循环内 _ask × N + 循环外 _ask_stream） │
└─────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│                    两边完全一样的部分                             │
├─────────────────────────────────────────────────────────────────┤
│  • system prompt                                                │
│  • Redis 历史存取逻辑                                           │
│  • handlers 分发表                                              │
│  • _search() 里的 order_by 白名单排序（比较价格就靠这个）        │
│  • 工具执行逻辑（_search / _list_categories）                    │
│  • 最多 5 轮工具调用保险丝                                      │
└─────────────────────────────────────────────────────────────────┘
'''